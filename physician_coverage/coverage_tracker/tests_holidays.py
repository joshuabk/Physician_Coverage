"""
Holidays added by hand: an admin turns a work day into a holiday
(e.g. Christmas Eve) on the Work Days page (/work-days/).

Run with:
    python manage.py test coverage_tracker.tests_holidays
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase

from .models import (Clinic, CoverageAssignment, ExtraHoliday, ExtraWorkday,
                     Physician, TimeOffRequest, UserProfile,
                     get_auto_holidays, get_extra_workdays, get_holiday_names,
                     get_holidays, is_workday)

MON, TUE, WED, EVE, XMAS, SAT, MON2 = (
    date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23),
    date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26), date(2026, 12, 28))
THANKSGIVING_SUNDAY = date(2026, 11, 22)


def workday(d):
    return is_workday(d, set(get_holidays(d.year)), get_extra_workdays(d.year))


class HolidayBase(TestCase):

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

    def request_off(self, physician, start, end, status='approved', rows=True):
        r = TimeOffRequest.objects.create(
            physician=physician, start_date=start, end_date=end,
            request_type='vacation', status=status)
        if rows:
            r.ensure_day_rows()
        return r

    def cover(self, covered=None, day=EVE):
        return CoverageAssignment.objects.create(
            clinic=self.clinic, covering_physician=self.lou,
            covered_physician=covered, date=day, hours=Decimal('8'))

    def add(self, day=EVE, confirm=True, name='Christmas Eve', **extra):
        data = {'date': day.isoformat(), 'name': name, **extra}
        if confirm:
            data['confirm'] = '1'
        return self.client.post('/work-days/holidays/add/', data, follow=True)

    def remove(self, day=EVE, confirm=True):
        pk = ExtraHoliday.objects.get(date=day).pk
        data = {'confirm': '1'} if confirm else {}
        return self.client.post(f'/work-days/holidays/{pk}/remove/', data, follow=True)


class HolidayRuleTests(HolidayBase):

    def test_christmas_eve_is_a_workday_by_default(self):
        self.assertTrue(workday(EVE))
        self.assertFalse(workday(XMAS))

    def test_added_date_becomes_a_holiday(self):
        ExtraHoliday.objects.create(date=EVE, name='Christmas Eve')
        self.assertFalse(workday(EVE))
        self.assertTrue(workday(WED))
        self.assertIn(EVE, get_holidays(2026))
        self.assertNotIn(EVE, get_holidays(2027))
        self.assertNotIn(EVE, get_auto_holidays(2026))
        self.assertEqual(get_holidays(2026), sorted(get_holidays(2026)))

    def test_holiday_names(self):
        ExtraHoliday.objects.create(date=EVE, name='Christmas Eve')
        ExtraHoliday.objects.create(date=WED)
        names = get_holiday_names(2026)
        self.assertEqual(names[EVE], 'Christmas Eve')
        self.assertEqual(names[WED], 'Holiday')
        self.assertEqual(names[XMAS], 'Christmas Day')
        self.assertEqual(names[date(2026, 11, 26)], 'Thanksgiving')
        self.assertEqual(set(names), set(get_holidays(2026)))

    def test_model_validation(self):
        ExtraWorkday.objects.create(date=date(2026, 12, 20))
        for bad in (SAT,                      # ordinary weekend day
                    XMAS,                     # built-in holiday
                    date(2026, 12, 20)):      # extra work day added by hand
            with self.assertRaises(ValidationError, msg=str(bad)):
                ExtraHoliday(date=bad).full_clean()
        ExtraHoliday(date=EVE).full_clean()
        # the automatic Thanksgiving Sunday is a work day, so it can be turned off
        ExtraHoliday(date=THANKSGIVING_SUNDAY).full_clean()

    def test_weekend_cannot_become_work_day_once_it_is_a_holiday(self):
        ExtraHoliday.objects.create(date=THANKSGIVING_SUNDAY)
        self.assertFalse(workday(THANKSGIVING_SUNDAY))


class HolidayAccessTests(HolidayBase):

    def test_admin_page_shows_holiday_form_and_built_in_holidays(self):
        resp = self.client.get('/work-days/')
        self.assertContains(resp, 'Add a holiday')
        self.assertContains(resp, 'Add a work day')
        self.assertContains(resp, 'Automatic every year')

    def test_non_admins_cannot_add_or_remove(self):
        for user in ('padmin', 'doc', 'nurse'):
            self.client.login(username=user, password='pw')
            self.client.post('/work-days/holidays/add/', {'date': EVE.isoformat(), 'confirm': '1'})
            self.assertFalse(ExtraHoliday.objects.exists(), user)
        h = ExtraHoliday.objects.create(date=EVE)
        for user in ('padmin', 'doc', 'nurse'):
            self.client.login(username=user, password='pw')
            self.client.post(f'/work-days/holidays/{h.pk}/remove/', {'confirm': '1'})
            self.assertTrue(ExtraHoliday.objects.exists(), user)

    def test_page_loads_when_who_added_it_is_unknown(self):
        # e.g. added in Django admin, or the user was deleted later
        ExtraHoliday.objects.create(date=EVE, name='Christmas Eve')
        ExtraHoliday.objects.create(date=date(2020, 12, 24))
        ExtraWorkday.objects.create(date=date(2026, 12, 20))
        ExtraWorkday.objects.create(date=date(2020, 12, 20))
        resp = self.client.get('/work-days/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Christmas Eve')
        h = ExtraHoliday.objects.get(date=EVE)
        self.assertEqual(self.client.post(f'/work-days/holidays/{h.pk}/remove/').status_code, 200)
        w = ExtraWorkday.objects.get(date=date(2026, 12, 20))
        self.assertEqual(self.client.post(f'/work-days/{w.pk}/remove/').status_code, 200)

    def test_get_changes_nothing(self):
        self.assertEqual(self.client.get('/work-days/holidays/add/').status_code, 302)
        h = ExtraHoliday.objects.create(date=EVE)
        self.assertEqual(self.client.get(f'/work-days/holidays/{h.pk}/remove/').status_code, 302)
        self.assertTrue(ExtraHoliday.objects.exists())
        self.assertEqual(self.client.post('/work-days/holidays/9999/remove/', {'confirm': '1'}).status_code, 404)


class AddHolidayTests(HolidayBase):

    def test_first_post_only_previews(self):
        req = self.request_off(self.nina, MON, MON2)
        self.cover(self.nina)
        resp = self.add(confirm=False)
        self.assertFalse(ExtraHoliday.objects.exists())
        self.assertContains(resp, 'Confirm new holiday')
        self.assertContains(resp, 'Thursday, December 24, 2026')
        self.assertContains(resp, 'Christmas Eve')
        self.assertContains(resp, str(self.nina))
        self.assertContains(resp, 'no longer charged to the balance')
        self.assertContains(resp, 'name="remove_coverage"')
        self.assertEqual(req.days.count(), 5)
        self.assertEqual(CoverageAssignment.objects.count(), 1)

    def test_preview_with_nothing_affected(self):
        resp = self.add(confirm=False)
        self.assertContains(resp, 'No time-off requests include this date.')
        self.assertNotContains(resp, 'name="remove_coverage"')

    def test_confirm_saves_with_name_and_user(self):
        resp = self.add()
        h = ExtraHoliday.objects.get()
        self.assertEqual((h.date, h.name, h.created_by.username), (EVE, 'Christmas Eve', 'boss'))
        self.assertContains(resp, 'is now a holiday')

    def test_rejects_weekend_built_in_duplicate_and_garbage(self):
        for bad, text in ((SAT, 'is a weekend day'), (XMAS, 'is already a holiday')):
            self.assertContains(self.add(bad), text, msg_prefix=str(bad))
        resp = self.client.post('/work-days/holidays/add/', {'date': 'nope', 'confirm': '1'}, follow=True)
        self.assertContains(resp, 'Pick a date.')
        self.assertFalse(ExtraHoliday.objects.exists())
        self.add()
        self.assertContains(self.add(), 'is already a holiday.')
        self.assertEqual(ExtraHoliday.objects.count(), 1)

    def test_approved_request_loses_the_day_and_balance_is_returned(self):
        req = self.request_off(self.nina, MON, MON2)      # Mon Tue Wed Thu + Mon (Fri is Christmas)
        self.assertEqual(self.nina.days_taken(2026), 5)
        resp = self.add()
        self.assertContains(resp, 'taken off 1 time-off request')
        self.assertEqual(list(req.days.order_by('date').values_list('date', flat=True)),
                         [MON, TUE, WED, MON2])
        self.assertEqual(self.nina.days_taken(2026), 4)
        self.assertEqual(req.duration_days, 4)

    def test_pending_legacy_and_cancelled_requests(self):
        pend = self.request_off(self.nina, WED, EVE, status='pending')
        legacy = self.request_off(self.pat, WED, EVE, rows=False)
        canc = self.request_off(self.pat, MON, EVE, status='cancelled', rows=False)
        self.assertEqual(self.pat.days_taken(2026), 2)
        self.add()
        self.assertEqual(list(pend.days.values_list('date', flat=True)), [WED])
        self.assertEqual(self.nina.days_pending(2026), 1)
        self.assertEqual(legacy.days.count(), 0)
        self.assertEqual(self.pat.days_taken(2026), 1)
        self.assertEqual(canc.days.count(), 0)

    def test_request_status_rolls_up(self):
        # Wednesday denied, Thursday approved: once Thursday is a holiday nothing is approved.
        req = self.request_off(self.nina, WED, EVE, status='pending')
        req.days.filter(date=WED).update(status='denied')
        req.days.filter(date=EVE).update(status='approved')
        req.sync_status_from_days()
        self.add()
        req.refresh_from_db()
        self.assertEqual(req.status, 'denied')

    def test_request_that_is_only_that_day_is_flagged(self):
        self.request_off(self.nina, EVE, EVE)
        self.assertContains(self.add(confirm=False), 'request will have no work days left')

    def test_coverage_removed_when_box_ticked(self):
        self.request_off(self.nina, MON, MON2)
        self.cover(self.nina)          # covering a physician
        CoverageAssignment.objects.create(   # routine clinic day at another clinic
            clinic=Clinic.objects.create(name='Buckhead'), covering_physician=self.lou,
            covered_physician=None, date=EVE, hours=Decimal('8'))
        resp = self.add(remove_coverage='1')
        self.assertEqual(CoverageAssignment.objects.filter(date=EVE).count(), 0)
        self.assertContains(resp, '2 coverage assignments removed.')

    def test_coverage_kept_when_box_not_ticked(self):
        self.cover(self.nina)
        self.cover(self.nina, day=WED)
        resp = self.add()
        self.assertEqual(CoverageAssignment.objects.filter(date=EVE).count(), 1)
        self.assertContains(resp, '1 coverage assignment on that date was kept and still counts toward locum pay.')

    def test_coverage_on_other_days_never_touched(self):
        self.cover(self.nina, day=WED)
        self.add(remove_coverage='1')
        self.assertEqual(CoverageAssignment.objects.filter(date=WED).count(), 1)

    def test_new_request_skips_the_holiday(self):
        self.add()
        req = self.request_off(self.nina, WED, MON2, status='pending')
        self.assertEqual(list(req.days.order_by('date').values_list('date', flat=True)), [WED, MON2])

    def test_repeating_locum_coverage_skips_the_holiday(self):
        self.add()
        self.client.post('/coverage/add/', {
            'clinic': self.clinic.pk, 'covering_physician': self.lou.pk,
            'date': '2026-12-17', 'hours': '8',
            'repeat_days': [3], 'repeat_until': '2026-12-31'})      # Thursdays
        self.assertEqual(
            list(CoverageAssignment.objects.order_by('date').values_list('date', flat=True)),
            [date(2026, 12, 17), date(2026, 12, 31)])

    def test_calendar_marks_the_holiday_and_other_pages_load(self):
        self.request_off(self.nina, MON, MON2)
        self.add()
        cal = self.client.get('/calendar/?year=2026&month=12')
        cell = lambda d: next(c for w in cal.context['weeks'] for c in w if c['date'] == d)
        self.assertFalse(cell(EVE)['is_workday'])
        self.assertEqual(cell(EVE)['holiday'], 'Christmas Eve')
        self.assertEqual(cell(XMAS)['holiday'], 'Christmas Day')
        self.assertIsNone(cell(WED)['holiday'])
        self.assertTrue(cell(WED)['is_workday'])
        self.assertContains(cal, 'Christmas Eve')
        for url in (f'/clinics/?date={EVE}', '/time-off/', '/time-off/approved-coverage/',
                    f'/availability/?date={EVE}', '/', '/work-days/', '/locum-costs/'):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertContains(self.client.get('/work-days/'), 'Christmas Eve')

    def test_thanksgiving_sunday_can_be_turned_off(self):
        req = self.request_off(self.nina, date(2026, 11, 20), date(2026, 11, 23))   # Fri, Sun, Mon
        self.assertEqual(req.days.count(), 3)
        self.add(THANKSGIVING_SUNDAY, name='')
        self.assertEqual(req.days.count(), 2)
        self.assertFalse(workday(THANKSGIVING_SUNDAY))


class RemoveHolidayTests(HolidayBase):

    def test_first_post_only_previews(self):
        req = self.request_off(self.nina, MON, MON2)
        self.add()
        resp = self.remove(confirm=False)
        self.assertTrue(ExtraHoliday.objects.exists())
        self.assertContains(resp, 'Confirm holiday removal')
        self.assertContains(resp, str(self.nina))
        self.assertContains(resp, 'charged to the balance')
        self.assertEqual(req.days.count(), 4)

    def test_confirm_brings_the_day_back(self):
        req = self.request_off(self.nina, MON, MON2)
        pend = self.request_off(self.pat, WED, EVE, status='pending')
        self.add()
        self.assertEqual(self.nina.days_taken(2026), 4)
        resp = self.remove()
        self.assertFalse(ExtraHoliday.objects.exists())
        self.assertTrue(workday(EVE))
        self.assertEqual(req.days.get(date=EVE).status, 'approved')
        self.assertEqual(pend.days.get(date=EVE).status, 'pending')
        self.assertEqual(self.nina.days_taken(2026), 5)
        self.assertContains(resp, 'is a normal work day again')
        self.assertContains(resp, '2 existing time-off requests now include that day.')

    def test_removed_coverage_is_not_restored(self):
        self.cover(self.nina)
        self.add(remove_coverage='1')
        self.remove()
        self.assertEqual(CoverageAssignment.objects.count(), 0)
