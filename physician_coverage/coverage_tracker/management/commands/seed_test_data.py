"""
Load test logins and sample data for local development / demos.

Usage:
    python manage.py seed_test_data                    # add anything missing
    python manage.py seed_test_data --reset            # wipe the sample data, rebuild it around today
    python manage.py seed_test_data --reset-passwords  # also reset passwords on logins that already exist
    python manage.py seed_test_data --logins-only      # just the six logins, no sample data

Test logins (one per kind of user):

    role              username     password        scope
    admin             superuser    radonc1         all
    physician         nroc_doc     nroc_doctor1    NROC
    physician         psa_doc      psa_doctor1     PSA
    physician_admin   nroc_admin   nroc_doc1       NROC
    physician_admin   psa_admin    psa_doc1        PSA
    nursing           nursing      northside1      all

These are shared TEST passwords. The command refuses to run when
DEBUG is False unless --force is given, so it can't be run against the
production server by accident.

Every sample physician has an @example.test e-mail address; that is how
--reset finds them (deleting a physician also removes their time off,
coverage, schedule, on-call and availability rows). Real records are never
touched. All dates are relative to the day the command is run, so --reset
moves the sample data to "now".
"""
import datetime
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from coverage_tracker.models import (
    Clinic, ClinicSchedule, CoverageAssignment, CoverageRequest,
    DayReassignment, OnCallSchedule, Physician, PhysicianAvailability,
    TimeOffRequest, UserProfile, get_extra_workdays, get_holidays, is_workday,
)

SEED_DOMAIN = 'example.test'
SEED_BY = 'seed_test_data'

# (username, password, role, scope, first name, last name, Django superuser?)
LOGINS = [
    ('superuser',  'radonc1',      'admin',           'all',  'Test', 'Administrator', True),
    ('nroc_doc',   'nroc_doctor1', 'physician',       'nroc', 'NROC', 'Physician',     False),
    ('psa_doc',    'psa_doctor1',  'physician',       'psa',  'PSA',  'Physician',     False),
    ('nroc_admin', 'nroc_doc1',    'physician_admin', 'nroc', 'NROC', 'Physician Admin', False),
    ('psa_admin',  'psa_doc1',     'physician_admin', 'psa',  'PSA',  'Physician Admin', False),
    ('nursing',    'northside1',   'nursing',         'all',  'Clinical', 'Staff',     False),
]

# (name, location)
CLINICS = [
    ('Alpharetta', 'Alpharetta, GA'),
    ('Buckhead',   'Atlanta, GA'),
    ('Cherokee',   'Canton, GA'),
    ('Forsyth',    'Cumming, GA'),
    ('Midtown',    'Atlanta, GA'),
]

# key: (first, last, type, weekly schedule)
# Weekly schedule = five entries Mon..Fri; each is a clinic name (full day),
# an (am clinic, pm clinic) pair, or None for a day with no clinic.
PHYSICIANS = {
    # NROC
    'adams':   ('Alice',  'Adams',   'regular', ['Alpharetta'] * 5),
    'baker':   ('Brian',  'Baker',   'regular', ['Buckhead', 'Buckhead', ('Buckhead', 'Midtown'), 'Buckhead', 'Buckhead']),
    'chen':    ('Carol',  'Chen',    'regular', ['Cherokee', 'Cherokee', 'Forsyth', 'Cherokee', 'Forsyth']),
    'diaz':    ('Daniel', 'Diaz',    'regular', ['Midtown', 'Midtown', 'Midtown', 'Alpharetta', 'Midtown']),
    'evans':   ('Erin',   'Evans',   'regular', ['Forsyth', 'Forsyth', 'Cherokee', 'Forsyth', None]),
    # PSA
    'patel':   ('Priya',  'Patel',   'psa',     ['Buckhead', 'Midtown', 'Buckhead', 'Midtown', 'Buckhead']),
    'quinn':   ('Peter',  'Quinn',   'psa',     ['Alpharetta', 'Forsyth', 'Alpharetta', 'Forsyth', 'Alpharetta']),
    'reyes':   ('Paula',  'Reyes',   'psa',     ['Cherokee', ('Cherokee', 'Midtown'), 'Cherokee', 'Cherokee', 'Cherokee']),
    'shah':    ('Philip', 'Shah',    'psa',     ['Midtown', 'Buckhead', 'Midtown', 'Buckhead', 'Midtown']),
}

# key: (first, last, hourly rate, agency, phone, contact notes, active?)
LOCUMS = {
    'lane':   ('Laura', 'Lane',   '225.00', 'Weatherby Healthcare', '404-555-0141',
               'Prefers text. Available Tue-Thu most weeks.', True),
    'moore':  ('Marcus', 'Moore', '240.00', 'CompHealth', '678-555-0172',
               'Call the agency first for anything under two weeks out.', True),
    'nguyen': ('Nora', 'Nguyen',  '210.00', 'LocumTenens.com', '770-555-0118',
               'Credentialed at Alpharetta and Forsyth only.', True),
    'olsen':  ('Owen', 'Olsen',   '230.00', 'CompHealth', '404-555-0199',
               'Contract ended - kept for cost history.', False),
}


class Command(BaseCommand):
    help = 'Create the six test logins and a set of sample data (clinics, physicians, time off, coverage).'

    def add_arguments(self, parser):
        parser.add_argument('--reset', action='store_true',
                            help='Delete the sample physicians (and everything attached to them) first, then rebuild.')
        parser.add_argument('--reset-passwords', action='store_true',
                            help='Reset the password and role of test logins that already exist.')
        parser.add_argument('--logins-only', action='store_true',
                            help='Create the logins only; skip the sample data.')
        parser.add_argument('--force', action='store_true',
                            help='Run even when DEBUG is False (not recommended).')

    # ── entry point ──────────────────────────────────────────────────────
    @transaction.atomic
    def handle(self, *args, **opts):
        if not settings.DEBUG and not opts['force']:
            raise CommandError(
                'DEBUG is False - this looks like a production server. These are shared '
                'test passwords; re-run with --force only if you really mean it.')

        self.today = timezone.localdate()
        self._holiday_cache = {}
        self.counts = {}

        self.stdout.write('\nTest logins\n' + '-' * 60)
        self._seed_logins(opts['reset_passwords'])

        if not opts['logins_only']:
            if opts['reset']:
                self._wipe()
            self._seed_data()
            self.stdout.write('\nSample data\n' + '-' * 60)
            for label, (made, total) in self.counts.items():
                self.stdout.write(f'  {label:<28} {made:>3} added   ({total} total)')

        self.stdout.write(self.style.SUCCESS('\nDone. Log in at http://127.0.0.1:8000/login/\n'))

    # ── logins ───────────────────────────────────────────────────────────
    def _seed_logins(self, reset_passwords):
        for username, password, role, scope, first, last, is_super in LOGINS:
            user = User.objects.filter(username=username).first()
            if user is None:
                user = User(username=username, first_name=first, last_name=last,
                            email=f'{username}@{SEED_DOMAIN}')
                # set_password skips the password validators on purpose:
                # these are the agreed test passwords.
                user.set_password(password)
                user.is_staff = user.is_superuser = is_super
                user.save()
                state = 'CREATED'
                apply_role = True
            elif reset_passwords:
                user.set_password(password)
                user.is_active = True
                user.is_staff = user.is_superuser = is_super
                user.save()
                state = 'RESET  '
                apply_role = True
            else:
                state = 'EXISTS '
                apply_role = False

            profile, made = UserProfile.objects.get_or_create(
                user=user, defaults={'role': role, 'scope': scope})
            if apply_role and not made:
                profile.role, profile.scope = role, scope
                profile.save()

            line = f'  {state}  {username:<11} {role:<16} scope={scope}'
            if state == 'EXISTS ':
                line += '   (left as is - use --reset-passwords to overwrite)'
                self.stdout.write(self.style.WARNING(line))
            else:
                self.stdout.write(self.style.SUCCESS(line))

    # ── date helpers ─────────────────────────────────────────────────────
    def _is_workday(self, d):
        if d.year not in self._holiday_cache:
            self._holiday_cache[d.year] = (set(get_holidays(d.year)), get_extra_workdays(d.year))
        holidays, extra = self._holiday_cache[d.year]
        return is_workday(d, holidays, extra)

    def _workday(self, offset):
        """The workday `offset` workdays from today (0 = today or the next
        workday, negative = in the past)."""
        d = self.today
        while not self._is_workday(d):
            d += datetime.timedelta(days=1)
        step = datetime.timedelta(days=1 if offset >= 0 else -1)
        remaining = abs(offset)
        while remaining:
            d += step
            if self._is_workday(d):
                remaining -= 1
        return d

    def _span(self, start_offset, length):
        """(start, end) covering `length` consecutive workdays."""
        return self._workday(start_offset), self._workday(start_offset + length - 1)

    def _count(self, label, made, model_qs):
        self.counts[label] = (made, model_qs.count())

    # ── wipe ─────────────────────────────────────────────────────────────
    def _wipe(self):
        qs = Physician.objects.filter(email__iendswith=f'@{SEED_DOMAIN}')
        n = qs.count()
        qs.delete()   # cascades to time off, coverage, schedules, on-call, availability
        self.stdout.write(self.style.WARNING(
            f'\n--reset: removed {n} sample physician(s) and everything attached to them.'))

    # ── sample data ──────────────────────────────────────────────────────
    def _seed_data(self):
        clinics = self._seed_clinics()
        docs = self._seed_physicians(clinics)
        locums = self._seed_locums()
        self._seed_time_off(docs, locums, clinics)
        self._seed_routine_coverage(locums, clinics)
        self._seed_reassignments(docs, clinics)
        self._seed_on_call(docs)
        self._seed_availability(locums)
        self._seed_psa_coverage_requests(docs)

    def _seed_clinics(self):
        clinics, made = {}, 0
        for name, location in CLINICS:
            clinic, created = Clinic.objects.get_or_create(
                name=name, defaults={'location': location})
            clinics[name] = clinic
            made += created
        self._count('Clinics', made, Clinic.objects.all())
        return clinics

    def _seed_physicians(self, clinics):
        docs, made, slots_made = {}, 0, 0
        for key, (first, last, ptype, week) in PHYSICIANS.items():
            p, created = Physician.objects.get_or_create(
                email=f'{first.lower()}.{last.lower()}@{SEED_DOMAIN}',
                defaults={
                    'first_name': first, 'last_name': last, 'physician_type': ptype,
                    'total_vacation_days': 25 if ptype == 'regular' else 20,
                    'total_cme_days': 5,
                    'phone': '404-555-01%02d' % (len(docs) + 10),
                })
            docs[key] = p
            made += created
            if not created:
                continue
            for day, entry in enumerate(week):
                if entry is None:
                    continue
                am, pm = entry if isinstance(entry, tuple) else (entry, entry)
                for session, clinic_name in (('am', am), ('pm', pm)):
                    ClinicSchedule.objects.create(
                        physician=p, clinic=clinics[clinic_name],
                        day_of_week=day, session=session)
                    slots_made += 1
            # keep the legacy clinic affiliation in sync, as the schedule form does
            p.assigned_clinics.set({row.clinic for row in p.clinic_schedule.all()})
        docs['evans'].availability_notes = 'Fridays are admin days - no clinic.'
        docs['evans'].save(update_fields=['availability_notes'])
        self._count('NROC / PSA physicians', made,
                    Physician.objects.filter(physician_type__in=['regular', 'psa']))
        self._count('Weekly clinic half-days', slots_made, ClinicSchedule.objects.all())
        return docs

    def _seed_locums(self):
        locums, made = {}, 0
        for key, (first, last, rate, agency, phone, notes, active) in LOCUMS.items():
            p, created = Physician.objects.get_or_create(
                email=f'{first.lower()}.{last.lower()}@{SEED_DOMAIN}',
                defaults={
                    'first_name': first, 'last_name': last, 'physician_type': 'locum',
                    'hourly_rate': Decimal(rate), 'agency': agency, 'phone': phone,
                    'contact_notes': notes, 'is_active': active,
                })
            locums[key] = p
            made += created
        self._count('Locums', made, Physician.objects.filter(physician_type='locum'))
        return locums

    # ── time off ─────────────────────────────────────────────────────────
    def _time_off(self, physician, start_offset, length, rtype, status, notes='',
                  day_statuses=None):
        """Create one request plus its per-day rows.

        day_statuses (optional) gives each workday its own status, for
        partially approved requests. Returns (request, created).
        """
        start, end = self._span(start_offset, length)
        req, created = TimeOffRequest.objects.get_or_create(
            physician=physician, start_date=start, end_date=end,
            defaults={'request_type': rtype, 'status': status, 'notes': notes})
        if not created:
            return req, False
        if status == 'cancelled':
            return req, True   # cancelled requests carry no day rows
        req.ensure_day_rows()
        rows = list(req.days.order_by('date'))
        for i, row in enumerate(rows):
            row.status = day_statuses[i] if day_statuses else status
            if row.status != 'pending':
                row.decided_by = SEED_BY
                row.decided_at = timezone.now()
            row.save()
        req.sync_status_from_days()
        return req, True

    def _cover(self, req, locum, clinic, hours='8.00', only=None, rate=None, note=''):
        """Assign `locum` to the approved days of `req` (or just the dates in `only`)."""
        made = 0
        for d in req.approved_workdays():
            if only is not None and d not in only:
                continue
            if CoverageAssignment.objects.filter(
                    covered_physician=req.physician, date=d).exists():
                continue
            if CoverageAssignment.objects.filter(
                    clinic=clinic, covering_physician=locum, date=d).exists():
                continue
            CoverageAssignment.objects.create(
                clinic=clinic, covering_physician=locum, covered_physician=req.physician,
                date=d, hours=Decimal(hours),
                hourly_rate_override=Decimal(rate) if rate else None, notes=note)
            made += 1
        return made

    def _seed_time_off(self, docs, locums, clinics):
        made = cov = 0
        A, P, D = 'approved', 'pending', 'denied'

        # ---- NROC ----------------------------------------------------
        # Out this week, every day covered by a locum.
        r, c = self._time_off(docs['adams'], -1, 4, 'vacation', A, 'Family trip')
        made += c
        if c:
            cov += self._cover(r, locums['lane'], clinics['Alpharetta'])

        # Approved, starts in about a week, NO locum yet -> "coverage needed".
        r, c = self._time_off(docs['baker'], 6, 3, 'vacation', A, 'Coverage still needed')
        made += c

        # Partially approved: Mon-Wed approved, Thu denied, Fri still pending.
        # Locum on the first two approved days only.
        r, c = self._time_off(docs['chen'], 10, 5, 'vacation', P, 'Partial approval example',
                              day_statuses=[A, A, A, D, P])
        made += c
        if c:
            first_two = set(r.approved_workdays()[:2])
            cov += self._cover(r, locums['moore'], clinics['Cherokee'], only=first_two)

        # Waiting on a decision.
        made += self._time_off(docs['diaz'], 15, 5, 'vacation', P, 'Spring break')[1]
        made += self._time_off(docs['evans'], 8, 2, 'personal', P)[1]
        made += self._time_off(docs['adams'], 22, 3, 'conference', P, 'ASTRO refresher course')[1]

        # Denied / cancelled.
        made += self._time_off(docs['baker'], 20, 2, 'vacation', D, 'Too many out that week')[1]
        made += self._time_off(docs['diaz'], 30, 3, 'vacation', 'cancelled', 'Plans changed')[1]

        # History: already taken (feeds vacation / CME balances and locum costs).
        r, c = self._time_off(docs['diaz'], -30, 5, 'vacation', A)
        made += c
        if c:
            cov += self._cover(r, locums['moore'], clinics['Midtown'])
        r, c = self._time_off(docs['evans'], -45, 3, 'conference', A, 'CME - annual meeting')
        made += c
        if c:
            cov += self._cover(r, locums['nguyen'], clinics['Forsyth'], hours='9.00',
                               rate='260.00', note='Short-notice rate')
        r, c = self._time_off(docs['chen'], -12, 1, 'sick', A)
        made += c
        if c:
            # Resolved without a locum.
            d = r.approved_workdays()[0]
            CoverageAssignment.objects.create(
                clinic=clinics['Cherokee'], covered_physician=docs['chen'], date=d,
                no_coverage_needed=True, no_coverage_reason='Light schedule - Dr. Evans absorbed the clinic')
        r, c = self._time_off(docs['baker'], -60, 4, 'vacation', A)
        made += c
        if c:
            cov += self._cover(r, locums['olsen'], clinics['Buckhead'])

        # ---- PSA -----------------------------------------------------
        r, c = self._time_off(docs['patel'], 1, 3, 'vacation', A, 'Covered')
        made += c
        if c:
            cov += self._cover(r, locums['moore'], clinics['Buckhead'])
        made += self._time_off(docs['quinn'], 7, 4, 'vacation', P)[1]
        made += self._time_off(docs['reyes'], 12, 2, 'conference', P, 'Board review course')[1]
        made += self._time_off(docs['shah'], 18, 3, 'vacation', D)[1]
        r, c = self._time_off(docs['reyes'], -20, 3, 'vacation', A)
        made += c
        if c:
            cov += self._cover(r, locums['lane'], clinics['Cherokee'])
        made += self._time_off(docs['shah'], 4, 1, 'personal', A, 'Approved - no locum assigned')[1]

        self._count('Time-off requests', made, TimeOffRequest.objects.all())
        self._time_off_cov = cov

    # ── other coverage ───────────────────────────────────────────────────
    def _seed_routine_coverage(self, locums, clinics):
        """A locum who routinely works a clinic two days a week (no covered
        physician) - shows as 'routine clinic day' on the Clinics page."""
        made = 0
        locum, clinic = locums['nguyen'], clinics['Forsyth']
        d = self.today - datetime.timedelta(weeks=4)
        end = self.today + datetime.timedelta(weeks=6)
        while d <= end:
            if d.weekday() in (1, 3) and self._is_workday(d):   # Tue, Thu
                _, created = CoverageAssignment.objects.get_or_create(
                    clinic=clinic, covering_physician=locum, date=d,
                    defaults={'hours': Decimal('8.00'), 'notes': 'Routine clinic day'})
                made += created
            d += datetime.timedelta(days=1)
        self._count('Locum coverage days', made + self._time_off_cov,
                    CoverageAssignment.objects.filter(no_coverage_needed=False))

    def _seed_reassignments(self, docs, clinics):
        made = 0
        for key, offset, clinic, session, note in [
            ('diaz',  2, 'Buckhead',   'full', 'Covering Buckhead for the day'),
            ('quinn', 3, 'Cherokee',   'pm',   'Afternoon tumor board'),
            ('evans', 5, 'Alpharetta', 'am',   ''),
        ]:
            _, created = DayReassignment.objects.get_or_create(
                physician=docs[key], date=self._workday(offset), session=session,
                defaults={'clinic': clinics[clinic], 'note': note})
            made += created
        self._count('One-day reassignments', made, DayReassignment.objects.all())

    def _seed_on_call(self, docs):
        made = 0
        nroc = [docs[k] for k in ('adams', 'baker', 'chen', 'diaz', 'evans')]
        psa = [docs[k] for k in ('patel', 'quinn', 'reyes', 'shah')]
        monday = self.today - datetime.timedelta(days=self.today.weekday())
        for i, week in enumerate(range(-2, 10)):
            start = monday + datetime.timedelta(weeks=week)
            for group, pool in (('nroc', nroc), ('psa', psa)):
                if OnCallSchedule.objects.filter(group=group, weekend_start_date=start).exists():
                    continue
                OnCallSchedule.objects.create(
                    group=group, physician=pool[i % len(pool)], weekend_start_date=start)
                made += 1
        self._count('On-call weeks', made, OnCallSchedule.objects.all())

    def _seed_availability(self, locums):
        made = 0
        for key, offset, available, notes in [
            ('lane',   3, True,  ''),
            ('lane',   4, True,  ''),
            ('lane',   9, False, 'Out of town'),
            ('moore',  6, True,  'Can do Buckhead or Midtown'),
            ('moore',  7, True,  ''),
            ('moore', 16, False, 'Working another contract'),
            ('nguyen', 6, True,  'Mornings only'),
        ]:
            _, created = PhysicianAvailability.objects.get_or_create(
                physician=locums[key], date=self._workday(offset),
                defaults={'is_available': available, 'notes': notes})
            made += created
        self._count('Locum availability entries', made, PhysicianAvailability.objects.all())

    def _seed_psa_coverage_requests(self, docs):
        made = 0
        for key, offset, status, notes in [
            ('patel', 14, 'pending',  'Needs a second physician for HDR day'),
            ('quinn', 11, 'approved', ''),
            ('reyes', 19, 'pending',  ''),
            ('shah',  -8, 'approved', ''),
            ('shah',  25, 'denied',   'No locum available'),
        ]:
            _, created = CoverageRequest.objects.get_or_create(
                physician=docs[key], requested_date=self._workday(offset),
                defaults={'status': status, 'notes': notes})
            made += created
        self._count('PSA coverage requests', made, CoverageRequest.objects.all())
