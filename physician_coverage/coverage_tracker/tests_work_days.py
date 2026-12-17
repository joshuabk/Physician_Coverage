"""
Extra work days: an admin turns a Saturday/Sunday into a work day
(/work-days/), so time off and locum pay are tracked for it.

Run with:
    python manage.py test coverage_tracker.tests_work_days
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase

from .models import (Clinic, CoverageAssignment, ExtraWorkday, Physician,
                     locum_fiscal_year_for,
                     TimeOffRequest, UserProfile, get_extra_workdays,
                     get_holidays, is_workday)

FRI, SAT, SUN, MON = (date(2026, 12, 18), date(2026, 12, 19),
                      date(2026, 12, 20), date(2026, 12, 21))
THANKSGIVING_SUNDAY = date(2026, 11, 22)


def workday(d):
    return is_workday(d, set(get_holidays(d.year)), get_extra_workdays(d.year))


class WorkDayBase(TestCase):

    @classmethod
    def setUpTestData(cls):
        def phys(first, last, ptype, **kw):
            return Physician.objects.create(
                first_name=first, last_name=last,
                email=f'{first.lower()}@t.org', physician_type=ptype, **kw)
        cls.nina = phys('Nina', 'Roc', 'regular')
        cls.pat = phys('Pat', 'Sa', 'psa')
        cls.lou = phys('Lou', 'Cummings', 'locum', hourly_rate=Decimal('200'))
        cls.clinic = Clinic.objects.create(name='Alpharetta')
        for name, role, scope in (('boss', 'admin', 'all'),
                                  ('padmin', 'physician_admin', 'psa'),
                                  ('doc', 'physician', 'nroc'),
                                  ('nurse', 'nursing', 'all')):
            u = User.objects.create_user(name, password='pw')
            UserProfile.objects.create(user=u, role=role, scope=scope)

    def setUp(self):
        self.client.login(username='boss', password='pw')

    def request_off(self, physician, start, end, status='approved', rows=True,
                    request_type='vacation'):
        r = TimeOffRequest.objects.create(
            physician=physician, start_date=start, end_date=end,
            request_type=request_type, status=status)
        if rows:
            r.ensure_day_rows()
        return r

    def add(self, day=SUN, confirm=True, note=''):
        data = {'date': day.isoformat(), 'note': note}
        if confirm:
            data['confirm'] = '1'
        return self.client.post('/work-days/add/', data, follow=True)

    def remove(self, day=SUN, confirm=True):
        pk = ExtraWorkday.objects.get(date=day).pk
        data = {'confirm': '1'} if confirm else {}
        return self.client.post(f'/work-days/{pk}/remove/', data, follow=True)


class WorkdayRuleTests(WorkDayBase):

    def test_weekend_is_not_a_workday_by_default(self):
        self.assertFalse(workday(SUN))
        self.assertFalse(workday(SAT))

    def test_added_date_becomes_a_workday(self):
        ExtraWorkday.objects.create(date=SUN)
        self.assertTrue(workday(SUN))
        self.assertFalse(workday(SAT))
        self.assertIn(SUN, get_extra_workdays(2026))
        self.assertNotIn(SUN, get_extra_workdays(2027))

    def test_thanksgiving_sunday_still_automatic(self):
        self.assertTrue(workday(THANKSGIVING_SUNDAY))
        self.assertIn(THANKSGIVING_SUNDAY, get_extra_workdays(2026))

    def test_model_rejects_weekday_holiday_and_automatic_day(self):
        for bad in (MON,                    # already a work day
                    date(2026, 7, 4),       # Saturday holiday
                    THANKSGIVING_SUNDAY):   # automatic
            with self.assertRaises(ValidationError, msg=str(bad)):
                ExtraWorkday(date=bad).full_clean()
        ExtraWorkday(date=SUN).full_clean()   # fine
        ExtraWorkday(date=SAT).full_clean()   # Saturdays allowed too


class AccessTests(WorkDayBase):

    def test_admin_sees_page(self):
        resp = self.client.get('/work-days/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Add a work day')
        # the automatic Thanksgiving Sunday of next year is listed
        self.assertContains(resp, 'Sunday before Thanksgiving')

    def test_non_admins_cannot_view_or_change(self):
        for user in ('padmin', 'doc', 'nurse'):
            self.client.login(username=user, password='pw')
            self.assertEqual(self.client.get('/work-days/').status_code, 302, user)
            self.client.post('/work-days/add/', {'date': SUN.isoformat(), 'confirm': '1'})
            self.assertFalse(ExtraWorkday.objects.exists(), user)
        ExtraWorkday.objects.create(date=SUN)
        pk = ExtraWorkday.objects.get().pk
        for user in ('padmin', 'doc', 'nurse'):
            self.client.login(username=user, password='pw')
            self.client.post(f'/work-days/{pk}/remove/', {'confirm': '1'})
            self.assertTrue(ExtraWorkday.objects.exists(), user)

    def test_anonymous_redirected_to_login(self):
        self.client.logout()
        resp = self.client.get('/work-days/')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/login/', resp['Location'])

    def test_calendar_link_admin_only(self):
        self.assertContains(self.client.get('/calendar/?year=2026&month=12'), '/work-days/')
        self.client.login(username='doc', password='pw')
        self.assertNotContains(self.client.get('/calendar/?year=2026&month=12'), '/work-days/')


class AddWorkDayTests(WorkDayBase):

    def test_first_post_only_previews(self):
        req = self.request_off(self.nina, FRI, MON)
        resp = self.add(confirm=False, note='Sunday before Christmas')
        self.assertFalse(ExtraWorkday.objects.exists())
        self.assertContains(resp, 'Confirm new work day')
        self.assertContains(resp, 'Sunday, December 20, 2026')
        self.assertContains(resp, str(self.nina))
        self.assertContains(resp, 'charged to the balance')
        self.assertEqual(req.days.count(), 2)          # nothing changed yet

    def test_preview_with_no_requests(self):
        resp = self.add(confirm=False)
        self.assertContains(resp, 'No existing time-off requests span this date.')

    def test_confirm_saves_with_note_and_user(self):
        resp = self.add(note='Sunday before Christmas')
        w = ExtraWorkday.objects.get()
        self.assertEqual((w.date, w.note, w.created_by.username),
                         (SUN, 'Sunday before Christmas', 'boss'))
        self.assertContains(resp, 'is now a work day')
        self.assertContains(resp, 'Sunday before Christmas')

    def test_rejects_weekday_holiday_duplicate_and_garbage(self):
        for bad, text in ((MON, 'already a work day'),
                          (date(2026, 7, 4), 'is a holiday'),
                          (THANKSGIVING_SUNDAY, 'already a work day')):
            resp = self.add(bad)
            self.assertContains(resp, text, msg_prefix=str(bad))
        resp = self.client.post('/work-days/add/', {'date': 'nonsense', 'confirm': '1'}, follow=True)
        self.assertContains(resp, 'Pick a date.')
        self.assertFalse(ExtraWorkday.objects.exists())
        self.add()
        resp = self.add()
        self.assertContains(resp, 'is already a work day.')
        self.assertEqual(ExtraWorkday.objects.count(), 1)

    def test_get_on_add_and_remove_changes_nothing(self):
        self.assertEqual(self.client.get('/work-days/add/').status_code, 302)
        ExtraWorkday.objects.create(date=SUN)
        pk = ExtraWorkday.objects.get().pk
        self.assertEqual(self.client.get(f'/work-days/{pk}/remove/').status_code, 302)
        self.assertTrue(ExtraWorkday.objects.exists())

    def test_approved_request_gains_an_approved_day_and_is_charged(self):
        req = self.request_off(self.nina, FRI, MON)            # Fri + Mon
        self.assertEqual(self.nina.days_taken(2026), 2)
        resp = self.add()
        self.assertContains(resp, '1 existing time-off request now includes that day.')
        self.assertEqual(
            list(req.days.order_by('date').values_list('date', 'status')),
            [(FRI, 'approved'), (SUN, 'approved'), (MON, 'approved')])
        self.assertEqual(self.nina.days_taken(2026), 3)
        self.assertEqual(req.duration_days, 3)

    def test_pending_and_denied_requests_inherit_their_status(self):
        pend = self.request_off(self.nina, FRI, MON, status='pending')
        den = self.request_off(self.pat, FRI, MON, status='denied')
        self.add()
        self.assertEqual(pend.days.get(date=SUN).status, 'pending')
        self.assertEqual(den.days.get(date=SUN).status, 'denied')
        self.assertEqual(self.nina.days_taken(2026), 0)
        self.assertEqual(self.nina.days_pending(2026), 3)

    def test_cancelled_and_non_spanning_requests_untouched(self):
        canc = self.request_off(self.nina, FRI, MON, status='cancelled', rows=False)
        other = self.request_off(self.pat, date(2026, 12, 14), FRI)   # ends before Sunday
        self.add()
        self.assertEqual(canc.days.count(), 0)
        self.assertEqual(other.days.count(), 5)

    def test_legacy_request_without_day_rows_counts_the_day(self):
        req = self.request_off(self.nina, FRI, MON, rows=False)
        self.assertEqual(self.nina.days_taken(2026), 2)
        self.add()
        self.assertEqual(req.days.count(), 0)                  # still legacy
        self.assertEqual(self.nina.days_taken(2026), 3)

    def test_denying_just_that_day_uncharges_it(self):
        req = self.request_off(self.nina, FRI, MON)
        self.add()
        day = req.days.get(date=SUN)
        self.client.post(f'/time-off/day/{day.pk}/deny/')
        self.assertEqual(self.nina.days_taken(2026), 2)
        req.refresh_from_db()
        self.assertEqual(req.status, 'approved')               # Fri + Mon still approved

    def test_new_request_over_the_weekend_includes_the_day(self):
        self.add()
        req = self.request_off(self.nina, SAT, SUN, status='pending')
        self.assertEqual(list(req.days.values_list('date', flat=True)), [SUN])

    def test_pages_render_on_the_extra_work_day(self):
        self.request_off(self.nina, FRI, MON)
        self.add()
        cal = self.client.get('/calendar/?year=2026&month=12')
        self.assertEqual(cal.status_code, 200)
        cell = next(c for week in cal.context['weeks'] for c in week if c['date'] == SUN)
        self.assertTrue(cell['is_workday'])
        sat = next(c for week in cal.context['weeks'] for c in week if c['date'] == SAT)
        self.assertFalse(sat['is_workday'])
        for url in (f'/clinics/?date={SUN}', '/time-off/', '/time-off/approved-coverage/',
                    f'/availability/?date={SUN}', '/'):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_locum_pay_is_tracked_for_the_day(self):
        req = self.request_off(self.nina, FRI, MON)
        self.add()
        # Sunday is offered in the group locum popup…
        popup = self.client.get(f'/time-off/?assign_req={req.pk}')
        self.assertContains(popup, f'locum_{SUN.isoformat()}')
        # …and an assignment on it rolls into the locum's hours and cost.
        CoverageAssignment.objects.create(
            clinic=self.clinic, covering_physician=self.lou,
            covered_physician=self.nina, date=SUN, hours=Decimal('8'))
        fy = locum_fiscal_year_for(SUN)
        self.assertEqual(self.lou.total_coverage_hours(fy), Decimal('8'))
        self.assertEqual(self.lou.total_coverage_cost(fy), Decimal('1600'))
        self.assertContains(self.client.get(f'/clinics/?date={SUN}'), 'Cummings')


class RemoveWorkDayTests(WorkDayBase):

    def test_first_post_only_previews_and_lists_what_is_kept(self):
        req = self.request_off(self.nina, FRI, MON)
        self.add()
        CoverageAssignment.objects.create(
            clinic=self.clinic, covering_physician=self.lou,
            covered_physician=self.nina, date=SUN, hours=Decimal('8'))
        resp = self.remove(confirm=False)
        self.assertTrue(ExtraWorkday.objects.exists())
        self.assertContains(resp, 'Confirm removal')
        self.assertContains(resp, 'no longer charged to the balance')
        self.assertContains(resp, '1 coverage assignment')
        self.assertEqual(req.days.count(), 3)

    def test_confirm_removes_day_rows_restores_balance_keeps_coverage(self):
        req = self.request_off(self.nina, FRI, MON)
        self.add()
        CoverageAssignment.objects.create(
            clinic=self.clinic, covering_physician=self.lou,
            covered_physician=self.nina, date=SUN, hours=Decimal('8'))
        self.assertEqual(self.nina.days_taken(2026), 3)
        resp = self.remove()
        self.assertFalse(ExtraWorkday.objects.exists())
        self.assertFalse(workday(SUN))
        self.assertEqual(list(req.days.order_by('date').values_list('date', flat=True)), [FRI, MON])
        self.assertEqual(self.nina.days_taken(2026), 2)
        self.assertEqual(CoverageAssignment.objects.filter(date=SUN).count(), 1)
        self.assertContains(resp, 'is no longer a work day')
        self.assertContains(resp, '1 coverage assignment on that date was kept')

    def test_request_status_rolls_up_after_removal(self):
        # Friday denied, Sunday approved: once Sunday goes, nothing is approved.
        self.add()
        req = self.request_off(self.nina, FRI, SUN, status='pending')
        req.days.filter(date=FRI).update(status='denied')
        req.days.filter(date=SUN).update(status='approved')
        req.sync_status_from_days()
        self.assertEqual(req.status, 'approved')
        self.remove()
        req.refresh_from_db()
        self.assertEqual(req.status, 'denied')

    def test_request_that_is_only_that_day_is_flagged_in_preview(self):
        self.add()
        self.request_off(self.nina, SUN, SUN)
        resp = self.remove(confirm=False)
        self.assertContains(resp, 'request will have no work days left')

    def test_unknown_work_day_is_404(self):
        self.assertEqual(self.client.post('/work-days/9999/remove/', {'confirm': '1'}).status_code, 404)
