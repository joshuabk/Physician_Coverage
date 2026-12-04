"""
The Clinics page must show the same people as "out" as the Calendar does.

Run with:
    python manage.py test coverage_tracker.tests_clinics_match_calendar

Two cases used to disagree:
  1. A physician whose day off was resolved as "no coverage needed" showed as
     "Present" on the Clinics page (the calendar correctly showed them off).
  2. A physician off on a day with no clinic on their schedule was not
     mentioned on the Clinics page at all.
"""
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.test import TestCase

from .models import (
    Clinic, ClinicSchedule, CoverageAssignment, Physician, TimeOffRequest,
    UserProfile,
)

MON = date(2026, 6, 15)            # Monday; no holidays this week
WEEK = [MON + timedelta(days=i) for i in range(5)]
TUE, WED, THU, FRI = WEEK[1:]


class ClinicsMatchCalendarTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.alpha = Clinic.objects.create(name='Alpharetta')
        cls.buck = Clinic.objects.create(name='Buckhead')

        def doc(first, last, ptype, clinic, days):
            p = Physician.objects.create(
                first_name=first, last_name=last, physician_type=ptype,
                email=f'{last.lower()}@t.org')
            for d in days:
                for s in ('am', 'pm'):
                    ClinicSchedule.objects.create(
                        physician=p, clinic=clinic, day_of_week=d, session=s)
            return p
        cls.adams = doc('Ann', 'Adams', 'regular', cls.alpha, range(5))
        cls.baker = doc('Bob', 'Baker', 'regular', cls.buck, range(4))   # no Friday clinic
        cls.patel = doc('Pia', 'Patel', 'psa', cls.buck, range(5))
        cls.locum = Physician.objects.create(
            first_name='Lou', last_name='Locum', physician_type='locum', email='lou@t.org')

        def off(p, start, end, statuses=None):
            req = TimeOffRequest.objects.create(
                physician=p, start_date=start, end_date=end,
                request_type='vacation', status='approved')
            req.ensure_day_rows()
            rows = list(req.days.order_by('date'))
            for i, row in enumerate(rows):
                row.status = statuses[i] if statuses else 'approved'
                row.save()
            req.sync_status_from_days()
            return req
        # Adams: off Mon-Wed. Mon covered by a locum, Tue "no coverage needed".
        off(cls.adams, MON, WED)
        CoverageAssignment.objects.create(
            clinic=cls.alpha, covering_physician=cls.locum,
            covered_physician=cls.adams, date=MON)
        CoverageAssignment.objects.create(
            clinic=cls.alpha, covered_physician=cls.adams, date=TUE,
            no_coverage_needed=True, no_coverage_reason='Light schedule')
        # Baker: off Thu + Fri; Friday has no clinic on his schedule.
        off(cls.baker, THU, FRI)
        # Patel (PSA): Wed approved, Thu denied, Fri pending.
        off(cls.patel, WED, FRI, ['approved', 'denied', 'pending'])

        admin = User.objects.create_user('boss', password='pw')
        UserProfile.objects.create(user=admin, role='admin', scope='all')

    def setUp(self):
        self.client.login(username='boss', password='pw')

    # ── helpers ──
    def clinics(self, day):
        resp = self.client.get(f'/clinics/?date={day}')
        self.assertEqual(resp.status_code, 200)
        return resp

    def clinics_out(self, day):
        ctx = self.clinics(day).context
        out = {s['physician'] for item in ctx['clinic_data']
               for s in item['staff_today'] if s['is_out']}
        return out | set(ctx['off_elsewhere'])

    def calendar_off(self, day):
        resp = self.client.get(f'/calendar/?year={day.year}&month={day.month}')
        for week in resp.context['weeks']:
            for cell in week:
                if cell['date'] == day:
                    return set(cell['off'])
        self.fail('day not on calendar')

    def staff_row(self, day, physician):
        for item in self.clinics(day).context['clinic_data']:
            for s in item['staff_today']:
                if s['physician'] == physician:
                    return item, s
        return None, None

    # ── the two pages agree ──
    def test_clinics_page_matches_calendar_every_day_of_the_week(self):
        expected = {
            MON: {self.adams},
            TUE: {self.adams},
            WED: {self.adams, self.patel},
            THU: {self.baker},
            FRI: {self.baker},
        }
        for day, who in expected.items():
            with self.subTest(day=day):
                self.assertEqual(self.calendar_off(day), who)
                self.assertEqual(self.clinics_out(day), who)

    # ── case 1: "no coverage needed" ──
    def test_no_coverage_needed_day_still_shows_out(self):
        item, row = self.staff_row(TUE, self.adams)
        self.assertTrue(row['is_out'])
        self.assertTrue(row['no_coverage'])
        html = self.clinics(TUE).content.decode()
        self.assertIn('Out today', html)
        self.assertIn('No coverage needed', html)
        self.assertIn('Light schedule', html)

    def test_no_coverage_needed_day_raises_no_coverage_warning(self):
        item, _ = self.staff_row(TUE, self.adams)
        self.assertEqual(item['regular_out'], [])
        self.assertEqual(item['out_links'], [])
        self.assertNotIn('Coverage needed', self.clinics(TUE).content.decode())

    def test_locum_covered_day_unchanged(self):
        item, row = self.staff_row(MON, self.adams)
        self.assertTrue(row['is_out'])
        self.assertFalse(row['no_coverage'])
        self.assertEqual(item['regular_out'], [self.adams])
        self.assertEqual(item['out_links'], [])            # already covered
        self.assertNotIn('No coverage needed', self.clinics(MON).content.decode())

    def test_uncovered_day_still_warns(self):
        item, row = self.staff_row(WED, self.adams)
        self.assertTrue(row['is_out'])
        self.assertEqual([o['physician'] for o in item['out_links']], [self.adams])
        self.assertIn('Coverage needed', self.clinics(WED).content.decode())

    # ── case 2: off on a day with no clinic ──
    def test_off_with_no_clinic_that_day_is_listed(self):
        resp = self.clinics(FRI)
        self.assertEqual(resp.context['off_elsewhere'], [self.baker])
        html = resp.content.decode()
        self.assertIn('Also Off Today', html)
        self.assertIn('Dr. Bob Baker', html)

    def test_no_extra_list_when_everyone_off_is_on_a_clinic(self):
        resp = self.clinics(THU)
        self.assertEqual(resp.context['off_elsewhere'], [])
        self.assertNotIn('Also Off Today', resp.content.decode())

    # ── per-day approval still respected ──
    def test_denied_and_pending_days_are_not_out(self):
        for day in (THU, FRI):
            _, row = self.staff_row(day, self.patel)
            self.assertFalse(row['is_out'])
            self.assertNotIn(self.patel, self.clinics(day).context['off_elsewhere'])
