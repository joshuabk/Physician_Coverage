"""
Dashboard locum costs: "Completed" (default) vs "Completed + Scheduled".

Run with:
    python manage.py test coverage_tracker.tests_dashboard_cost_view

By default the dashboard's locum hours / cost count only assignments dated
today or earlier. The dropdown (?cost_view=all) adds coverage that is already
scheduled for later in the fiscal year.
"""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase

from .models import Clinic, CoverageAssignment, Physician, UserProfile

TODAY = date(2026, 6, 15)          # a Monday, mid fiscal year


class _FixedDate(date):
    @classmethod
    def today(cls):
        return TODAY


class DashboardCostViewTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.locum = Physician.objects.create(
            first_name='Lou', last_name='Cummings', email='lou@t.org',
            physician_type='locum', hourly_rate=Decimal('100.00'))
        cls.clinic = Clinic.objects.create(name='Test Clinic')

        def shift(d, hours='8.00', **kw):
            return CoverageAssignment.objects.create(
                clinic=cls.clinic, covering_physician=cls.locum, date=d,
                hours=Decimal(hours), **kw)
        shift(TODAY - timedelta(days=14))                    # past      $800
        shift(TODAY - timedelta(days=7), hours='4.00',
              hourly_rate_override=Decimal('150.00'))        # past      $600 (override)
        shift(TODAY)                                         # today     $800
        shift(TODAY + timedelta(days=1))                     # future    $800
        shift(TODAY + timedelta(days=30), hours='10.00')     # future  $1,000
        shift(date(TODAY.year + 1, 1, 5))                    # next FY - never counted

        admin = User.objects.create_user('boss', password='pw')
        UserProfile.objects.create(user=admin, role='admin', scope='all')

    def setUp(self):
        patcher = mock.patch('coverage_tracker.views.date', _FixedDate)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.login(username='boss', password='pw')

    def get(self, query=''):
        resp = self.client.get('/' + query)
        self.assertEqual(resp.status_code, 200)
        return resp

    # ── model helpers ──
    def test_model_totals_unchanged_without_through(self):
        self.assertEqual(self.locum.total_coverage_hours(TODAY.year), Decimal('38.00'))
        self.assertEqual(self.locum.total_coverage_cost(TODAY.year), Decimal('4000.00'))

    def test_model_through_caps_at_date_inclusive(self):
        self.assertEqual(
            self.locum.total_coverage_hours(TODAY.year, through=TODAY), Decimal('20.00'))
        self.assertEqual(
            self.locum.total_coverage_cost(TODAY.year, through=TODAY), Decimal('2200.00'))

    def test_model_through_before_any_shift_is_zero(self):
        early = date(TODAY.year, 1, 1)
        self.assertEqual(self.locum.total_coverage_hours(TODAY.year, through=early), Decimal('0.00'))
        self.assertEqual(self.locum.total_coverage_cost(TODAY.year, through=early), Decimal('0.00'))

    # ── dashboard ──
    def test_default_is_occurred_only(self):
        ctx = self.get().context
        self.assertEqual(ctx['cost_view'], 'occurred')
        self.assertEqual(ctx['total_locum_hours'], Decimal('20.00'))
        self.assertEqual(ctx['total_locum_cost'], Decimal('2200.00'))
        self.assertEqual(ctx['locum_summaries'][0]['cost'], Decimal('2200.00'))

    def test_all_includes_scheduled_future(self):
        ctx = self.get('?cost_view=all').context
        self.assertEqual(ctx['cost_view'], 'all')
        self.assertEqual(ctx['total_locum_hours'], Decimal('38.00'))
        self.assertEqual(ctx['total_locum_cost'], Decimal('4000.00'))

    def test_unknown_value_falls_back_to_occurred(self):
        ctx = self.get('?cost_view=bogus').context
        self.assertEqual(ctx['cost_view'], 'occurred')
        self.assertEqual(ctx['total_locum_cost'], Decimal('2200.00'))

    def test_past_year_is_the_same_in_both_views(self):
        last = TODAY.year - 1
        CoverageAssignment.objects.create(
            clinic=self.clinic, covering_physician=self.locum,
            date=date(last, 3, 2), hours=Decimal('8.00'))
        a = self.get(f'?cost_year={last}').context['total_locum_cost']
        b = self.get(f'?cost_year={last}&cost_view=all').context['total_locum_cost']
        self.assertEqual(a, Decimal('800.00'))
        self.assertEqual(a, b)

    def test_dropdown_renders_with_current_choice_selected(self):
        html = self.get().content.decode()
        self.assertIn('name="cost_view"', html)
        self.assertIn('<option value="occurred" selected>', html)
        self.assertIn('>Completed</option>', html)
        self.assertIn('>Completed + Scheduled</option>', html)
        self.assertNotIn('Occurred', html)
        self.assertIn('Future coverage is not included', html)
        html = self.get('?cost_view=all').content.decode()
        self.assertIn('<option value="all" selected>', html)
        self.assertIn('including coverage scheduled after today', html)

    def test_dropdown_is_in_the_page_header_form_with_year(self):
        """One form at the top of the page holds both Year and the cost
        dropdown, so changing either keeps the other."""
        html = self.get('?year=2025&cost_view=all').content.decode()
        header = html[html.index('class="page-header"'):html.index('class="stats-grid"')]
        self.assertEqual(html.count('name="cost_view"'), 1)
        self.assertIn('name="cost_view"', header)
        self.assertIn('name="year" value="2025"', header)
        self.assertEqual(header.count('<form'), 1)
        self.assertIn('<option value="all" selected>', header)

    def test_go_button_sits_next_to_year_before_dropdown(self):
        html = self.get().content.decode()
        header = html[html.index('class="page-header"'):html.index('class="stats-grid"')]
        year, go, dropdown = (header.index('name="year"'), header.index('>Go</button>'),
                              header.index('name="cost_view"'))
        self.assertLess(year, go)
        self.assertLess(go, dropdown)

    def test_dropdown_uses_dark_form_control_styling(self):
        """.form-control gives the option list the dark background; without
        it the browser draws light text on a white list."""
        html = self.get().content.decode()
        tag = html[html.index('<select id="cost-view"'):]
        tag = tag[:tag.index('>')]
        self.assertIn('class="form-control"', tag)
        self.assertNotIn('background', tag)

    def test_dropdown_keeps_cost_year_when_given(self):
        self.assertIn('<input type="hidden" name="cost_year" value="2025">',
                      self.get('?cost_year=2025').content.decode())
        self.assertNotIn('name="cost_year"', self.get().content.decode())
