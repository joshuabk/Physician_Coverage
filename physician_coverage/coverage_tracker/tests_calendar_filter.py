"""
Physician filter on the Calendar page (?physician=<pk>).

Run with:
    python manage.py test coverage_tracker.tests_calendar_filter
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from .models import (Clinic, ClinicSchedule, CoverageAssignment, DayReassignment,
                     Physician, TimeOffRequest, UserProfile)

MON, TUE, WED = date(2026, 7, 13), date(2026, 7, 14), date(2026, 7, 15)


class CalendarPhysicianFilterTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        def phys(first, last, ptype, **kw):
            return Physician.objects.create(
                first_name=first, last_name=last,
                email=f'{first.lower()}@t.org', physician_type=ptype, **kw)
        cls.nina = phys('Nina', 'Roc', 'regular')
        cls.ned = phys('Ned', 'Nolan', 'regular')
        cls.pat = phys('Pat', 'Sa', 'psa')
        cls.lou = phys('Lou', 'Cummings', 'locum')
        cls.gone = phys('Iggy', 'Gone', 'regular', is_active=False)
        cls.a = Clinic.objects.create(name='Alpharetta')
        cls.b = Clinic.objects.create(name='Buckhead')
        # Nina: Mon full day at A, Tue AM at A + PM at B
        for dow, sess, c in [(0, 'am', cls.a), (0, 'pm', cls.a),
                             (1, 'am', cls.a), (1, 'pm', cls.b)]:
            ClinicSchedule.objects.create(
                physician=cls.nina, clinic=c, day_of_week=dow, session=sess)
        # Ned: Mon full day at A too
        for sess in ('am', 'pm'):
            ClinicSchedule.objects.create(
                physician=cls.ned, clinic=cls.a, day_of_week=0, session=sess)
        # Ned is off Monday, covered by locum Lou at A
        r = TimeOffRequest.objects.create(
            physician=cls.ned, start_date=MON, end_date=MON,
            request_type='vacation', status='approved')
        r.ensure_day_rows()
        r.days.update(status='approved')
        CoverageAssignment.objects.create(
            clinic=cls.a, covering_physician=cls.lou, covered_physician=cls.ned,
            date=MON, hours=Decimal('6.5'))
        for name, role in (('boss', 'admin'), ('doc', 'physician'), ('nurse', 'nursing')):
            u = User.objects.create_user(name, password='pw')
            UserProfile.objects.create(user=u, role=role, scope='all' if role != 'physician' else 'nroc')

    def get(self, physician=None, user='boss', extra=''):
        self.client.login(username=user, password='pw')
        q = f'&physician={physician.pk}' if physician else ''
        self.resp = self.client.get(f'/calendar/?year=2026&month=7{q}{extra}')
        return self.resp

    def cell(self, d):
        for week in self.resp.context['weeks']:
            for c in week:
                if c['date'] == d:
                    return c

    def summary(self, d):
        return self.resp.context['day_summaries'][d.isoformat()]

    def test_unfiltered_calendar_unchanged(self):
        self.get()
        self.assertIsNone(self.resp.context['selected_physician'])
        self.assertNotIn('mine', self.cell(MON))
        names = [s['name'] for s in self.summary(MON)['clinics'][0]['staff']]
        self.assertEqual(names, ['Dr. Ned Nolan', 'Dr. Nina Roc'])
        self.assertContains(self.resp, '1 off')

    def test_dropdown_grouped_active_only(self):
        self.get()
        groups = {g['label']: g['physicians'] for g in self.resp.context['filter_groups']}
        self.assertCountEqual(groups['NROC'], [self.nina, self.ned])
        self.assertEqual(groups['PSA'], [self.pat])
        self.assertEqual(groups['Locums'], [self.lou])

    def test_filter_shows_clinic_and_session_per_day(self):
        self.get(self.nina)
        self.assertEqual(self.resp.context['selected_physician'], self.nina)
        self.assertEqual([(m['clinic'], m['label']) for m in self.cell(MON)['mine']],
                         [('Alpharetta', 'Full day')])
        self.assertEqual([(m['clinic'], m['label']) for m in self.cell(TUE)['mine']],
                         [('Alpharetta', 'AM'), ('Buckhead', 'PM')])
        self.assertEqual(self.cell(WED)['mine'], [])
        html = self.resp.content.decode()
        self.assertIn('cal-mine-clinic">Buckhead', html)

    def test_panel_narrowed_to_selected_physician(self):
        self.get(self.nina)
        s = self.summary(MON)
        self.assertEqual([st['name'] for c in s['clinics'] for st in c['staff']],
                         ['Dr. Nina Roc'])
        self.assertEqual(s['off'], [])          # Ned's time off not shown

    def test_off_day_and_covering_locum(self):
        self.get(self.ned)
        c = self.cell(MON)
        self.assertTrue(c['mine_off'])
        self.assertTrue(c['mine'][0]['out'])
        self.assertEqual(c['mine_covered_by'], 'Dr. Lou Cummings')
        self.assertEqual(self.summary(MON)['off'], ['Dr. Ned Nolan'])
        self.assertEqual(self.resp.context['sel_days_off'], 1)
        # other Mondays in July 2026 (6, 20, 27) are working days
        self.assertEqual(self.resp.context['sel_days_working'], 3)

    def test_locum_shows_coverage_shifts(self):
        self.get(self.lou)
        m = self.cell(MON)['mine']
        self.assertEqual(len(m), 1)
        self.assertEqual(m[0]['clinic'], 'Alpharetta')
        self.assertEqual(m[0]['label'], '6.5 hrs')
        self.assertEqual(m[0]['covering'], 'Dr. Ned Nolan')
        self.assertEqual(self.summary(MON)['covering'],
                         [{'clinic': 'Alpharetta', 'hours': '6.5 hrs', 'for': 'Dr. Ned Nolan'}])
        self.assertEqual(self.resp.context['sel_days_working'], 1)

    def test_reassignment_reflected(self):
        DayReassignment.objects.create(
            physician=self.nina, clinic=self.b, date=MON, session='full')
        self.get(self.nina)
        m = self.cell(MON)['mine']
        self.assertEqual([(x['clinic'], x['label'], x['reassigned']) for x in m],
                         [('Buckhead', 'Full day', True)])

    def test_month_navigation_keeps_filter(self):
        self.get(self.nina)
        html = self.resp.content.decode()
        self.assertIn(f'/calendar/?year=2026&month=8&physician={self.nina.pk}', html)
        self.assertIn(f'/calendar/?year=2026&month=6&physician={self.nina.pk}', html)

    def test_bad_or_inactive_physician_ignored(self):
        for q in ('&physician=abc', '&physician=999999', f'&physician={self.gone.pk}'):
            self.get(extra=q)
            self.assertEqual(self.resp.status_code, 200)
            self.assertIsNone(self.resp.context['selected_physician'])

    def test_available_to_physician_and_nursing_logins(self):
        for u in ('doc', 'nurse'):
            self.get(self.pat, user=u)
            self.assertEqual(self.resp.status_code, 200)
            self.assertEqual(self.resp.context['selected_physician'], self.pat)
