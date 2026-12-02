"""
PSA physician administrators get a READ-ONLY view of NROC time-off requests.

Run with:
    python manage.py test coverage_tracker.tests_psa_admin_nroc_view

They see NROC pending/approved requests on the Time Off page alongside PSA
ones, but cannot approve, deny, cancel, or edit them from that page.
(Locum coverage for approved requests is still assignable from the Coverage
page, which is open to every approver for both groups, as before.)
NROC physician admins and PSA physicians are unchanged.
"""
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase

from .models import (Clinic, CoverageAssignment, Physician, TimeOffRequest,
                     UserProfile)

MON, TUE = date(2026, 10, 5), date(2026, 10, 6)


class PsaAdminNrocViewTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        def phys(first, last, ptype):
            return Physician.objects.create(
                first_name=first, last_name=last,
                email=f'{first.lower()}@t.org', physician_type=ptype)
        cls.nroc1 = phys('Nina', 'North', 'regular')
        cls.nroc2 = phys('Ned', 'Nolan', 'regular')
        cls.psa1 = phys('Paul', 'South', 'psa')
        cls.locum = phys('Lou', 'Cummings', 'locum')
        cls.clinic = Clinic.objects.create(name='Test Clinic')

        def req(p, status):
            r = TimeOffRequest.objects.create(
                physician=p, start_date=MON, end_date=TUE,
                request_type='vacation', status=status)
            r.ensure_day_rows()
            r.days.update(status=status)
            return r
        cls.nroc_pending = req(cls.nroc1, 'pending')
        cls.nroc_approved = req(cls.nroc2, 'approved')
        cls.psa_pending = req(cls.psa1, 'pending')
        cls.nroc_denied = TimeOffRequest.objects.create(
            physician=cls.nroc1, start_date=date(2026, 11, 2),
            end_date=date(2026, 11, 2), request_type='vacation', status='denied')

        def make(username, role, scope):
            u = User.objects.create_user(username, password='pw')
            UserProfile.objects.create(user=u, role=role, scope=scope)
            return u
        make('psa_admin', 'physician_admin', 'psa')
        make('nroc_admin', 'physician_admin', 'nroc')
        make('psa_phys', 'physician', 'psa')

    def login(self, username):
        self.client.login(username=username, password='pw')

    def items(self):
        resp = self.client.get('/time-off/')
        self.html = resp.content.decode()
        return {i['req'].pk: i for i in resp.context['enriched_requests']}

    # ── viewing ──
    def test_psa_admin_sees_nroc_pending_and_approved(self):
        self.login('psa_admin')
        items = self.items()
        self.assertIn(self.nroc_pending.pk, items)
        self.assertIn(self.nroc_approved.pk, items)
        self.assertIn(self.psa_pending.pk, items)
        self.assertNotIn(self.nroc_denied.pk, items)

    def test_nroc_rows_are_read_only_psa_rows_actionable(self):
        self.login('psa_admin')
        items = self.items()
        self.assertFalse(items[self.nroc_pending.pk]['can_act'])
        self.assertFalse(items[self.nroc_approved.pk]['can_act'])
        self.assertTrue(items[self.psa_pending.pk]['can_act'])

    def test_no_action_controls_rendered_for_nroc_rows(self):
        self.login('psa_admin')
        self.items()
        for r in (self.nroc_pending, self.nroc_approved):
            self.assertNotIn(f'/time-off/{r.pk}/approve/', self.html)
            self.assertNotIn(f'/time-off/{r.pk}/deny/', self.html)
            self.assertNotIn(f'/time-off/{r.pk}/cancel/', self.html)
            self.assertNotIn(f'/time-off/{r.pk}/assign-locum/', self.html)
            self.assertNotIn(f'assign_req={r.pk}', self.html)
            for d in r.days.all():
                self.assertNotIn(f'/time-off/day/{d.pk}/', self.html)
        self.assertIn(f'/time-off/{self.psa_pending.pk}/approve/', self.html)
        self.assertIn('View only', self.html)

    def test_dropdown_includes_nroc_and_filter_works(self):
        self.login('psa_admin')
        resp = self.client.get(f'/time-off/?physician={self.nroc1.pk}')
        self.assertCountEqual(list(resp.context['physicians']),
                              [self.nroc1, self.nroc2, self.psa1])
        self.assertEqual([i['req'].pk for i in resp.context['enriched_requests']],
                         [self.nroc_pending.pk])

    # ── acting is blocked server-side ──
    def test_cannot_approve_or_deny_nroc_request(self):
        self.login('psa_admin')
        self.client.post(f'/time-off/{self.nroc_pending.pk}/approve/')
        self.client.post(f'/time-off/{self.nroc_pending.pk}/deny/')
        self.nroc_pending.refresh_from_db()
        self.assertEqual(self.nroc_pending.status, 'pending')
        self.assertEqual(self.nroc_pending.days.filter(status='pending').count(), 2)

    def test_cannot_approve_or_deny_nroc_day(self):
        self.login('psa_admin')
        day = self.nroc_pending.days.first()
        self.client.post(f'/time-off/day/{day.pk}/approve/')
        day.refresh_from_db()
        self.assertEqual(day.status, 'pending')
        day2 = self.nroc_approved.days.first()
        self.client.post(f'/time-off/day/{day2.pk}/deny/')
        day2.refresh_from_db()
        self.assertEqual(day2.status, 'approved')

    def test_cannot_cancel_or_edit_nroc_request(self):
        self.login('psa_admin')
        self.client.post(f'/time-off/{self.nroc_approved.pk}/cancel/')
        self.nroc_approved.refresh_from_db()
        self.assertEqual(self.nroc_approved.status, 'approved')
        resp = self.client.get(f'/time-off/{self.nroc_approved.pk}/edit/')
        self.assertEqual(resp.status_code, 302)

    def test_no_assign_popup_for_nroc_request_on_time_off_page(self):
        self.login('psa_admin')
        resp = self.client.get(f'/time-off/?assign_req={self.nroc_approved.pk}')
        self.assertIsNone(resp.context['assign_req_ctx'])

    # ── Clinics + Coverage pages ──
    def test_psa_admin_can_view_clinics_page_read_only(self):
        self.login('psa_admin')
        resp = self.client.get('/clinics/')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn('Test Clinic', html)
        for control in ('/clinics/add/', f'/clinics/{self.clinic.pk}/edit/',
                        '/clinics/assign-day/', '/clinics/reassign/',
                        '/coverage/end-routine/'):
            self.assertNotIn(control, html)

    def test_psa_admin_cannot_change_clinics(self):
        self.login('psa_admin')
        self.assertEqual(self.client.get('/clinics/add/').status_code, 302)
        self.assertEqual(
            self.client.get(f'/clinics/{self.clinic.pk}/edit/').status_code, 302)
        self.client.post('/clinics/add/', {'name': 'Sneaky'})
        self.assertFalse(Clinic.objects.filter(name='Sneaky').exists())

    def test_psa_admin_nav_has_clinics_link(self):
        self.login('psa_admin')
        self.assertIn('href="/clinics/"', self.client.get('/time-off/').content.decode())
        self.login('nroc_admin')
        self.assertNotIn('href="/clinics/"', self.client.get('/time-off/').content.decode())

    def test_nroc_admin_and_physicians_still_blocked_from_clinics(self):
        for u in ('nroc_admin', 'psa_phys'):
            self.login(u)
            self.assertEqual(self.client.get('/clinics/').status_code, 302)

    def test_psa_admin_coverage_page_shows_both_groups(self):
        self.login('psa_admin')
        resp = self.client.get(f'/time-off/approved-coverage/?year={MON.year}')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn(str(self.nroc2), html)
        self.assertNotIn(f'/physicians/{self.nroc2.pk}/', html)
        # Assign page opens from the Coverage page (not bounced)
        resp = self.client.get(f'/time-off/{self.nroc_approved.pk}/assign-locum/')
        self.assertEqual(resp.status_code, 200)

    def test_psa_admin_can_still_approve_psa(self):
        self.login('psa_admin')
        self.client.post(f'/time-off/{self.psa_pending.pk}/approve/')
        self.psa_pending.refresh_from_db()
        self.assertEqual(self.psa_pending.status, 'approved')

    # ── Locum Reports ──
    def test_psa_admin_can_run_locum_report(self):
        CoverageAssignment.objects.create(
            clinic=self.clinic, covering_physician=self.locum,
            covered_physician=self.nroc2, date=MON, hours=6)
        self.login('psa_admin')
        resp = self.client.get(
            f'/locum-reports/?locum={self.locum.pk}&month={MON:%Y-%m}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['locum'], self.locum)
        self.assertEqual(len(resp.context['rows']), 1)
        self.assertEqual(resp.context['total_hours'], 6)
        html = resp.content.decode()
        # Nav: one "Locums" dropdown holding Reports + Contacts (no Costs)
        self.assertEqual(html.count('<li class="nav-dropdown">'), 1)
        self.assertIn('href="/locum-reports/"', html)
        self.assertIn('href="/locum-contacts/"', html)
        self.assertNotIn('href="/locum-costs/"', html)

    def test_locum_reports_still_blocked_for_others(self):
        for u in ('nroc_admin', 'psa_phys'):
            self.login(u)
            self.assertEqual(self.client.get('/locum-reports/').status_code, 302)
            self.assertNotIn('href="/locum-reports/"',
                             self.client.get('/time-off/').content.decode())

    def test_locum_costs_still_admin_only(self):
        self.login('psa_admin')
        self.assertEqual(self.client.get('/locum-costs/').status_code, 302)

    # ── other roles unchanged ──
    def test_nroc_admin_still_sees_nroc_only(self):
        self.login('nroc_admin')
        items = self.items()
        self.assertNotIn(self.psa_pending.pk, items)
        self.assertTrue(items[self.nroc_pending.pk]['can_act'])

    def test_psa_physician_still_sees_psa_only(self):
        self.login('psa_phys')
        items = self.items()
        self.assertEqual(list(items), [self.psa_pending.pk])
