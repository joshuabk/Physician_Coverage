from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from django.db.models import Q, Sum, Count
from django.http import JsonResponse
from django.utils import timezone
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import datetime
import calendar
import json

from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.forms import AuthenticationForm
from django.core.mail import EmailMessage
from django.conf import settings
from django.db import IntegrityError, transaction
from django.core.exceptions import ValidationError


#admin    user: superuser, pass:radonc1  

#physician   user: nroc_doc, pass: nroc_doctor1  

#physician   user: psa_doc,  pass: psa_doctor1 

#physician_admin  user: nroc_admin,  pass: nroc_doc1  

#physician_admin  user: psa_admin,  pass: psa_doc1,  

#nursing          user: nursing     pass: northside1 



from .models import (
    Physician, Clinic, TimeOffRequest, CoverageAssignment, PhysicianAvailability,
    CoverageRequest, UserProfile, OnCallSchedule, ClinicSchedule, DayReassignment,
    TimeOffDay, ExtraWorkday, ExtraHoliday,
    get_holidays, get_auto_holidays, get_holiday_names,
    get_extra_workdays, get_auto_extra_workdays, is_workday, current_fiscal_year, fiscal_year_range, fiscal_year_range,
    current_locum_fiscal_year, locum_fiscal_year_range,
)

from .forms import (
    TimeOffRequestForm, CoverageAssignmentForm,
    PhysicianAvailabilityForm, PhysicianForm, ClinicForm, OnCallScheduleForm,
    WeeklyScheduleForm,
)

from .decorators import login_required_custom, admin_required, can_approve_required, clinic_access_required, locum_contacts_access_required


# Maps a UserProfile.scope value to the Physician.physician_type values it covers.
SCOPE_TO_TYPE = {'nroc': ['regular'], 'psa': ['psa'], 'all': ['regular', 'psa']}


def _is_approved_on(req, day):
    """True if `req` covers `day` as an individually-approved day.

    Per-day approval aware, with a fallback for legacy requests that predate
    the TimeOffDay rows (there, the request-level status governs the whole
    date range, as before).
    """
    rows = list(req.days.all())
    if rows:
        return any(d.date == day and d.status == 'approved' for d in rows)
    return req.status == 'approved' and req.start_date <= day <= req.end_date


def _int_param(request, name, default):
    """Read an int query param, falling back to default on garbage input."""
    try:
        return int(request.GET.get(name, default))
    except (TypeError, ValueError):
        return default


def _scope_types(profile):
    """Physician types this login may act on. Admins cover everything."""
    if profile is None:
        return []
    if profile.is_admin:
        return ['regular', 'psa']
    return SCOPE_TO_TYPE.get(profile.scope, [])


def _view_types(profile):
    """Physician types whose time-off requests this login may SEE on the
    Time Off page. Normally the same as what it may act on, with one
    extension: PSA physician administrators also get a read-only view of
    NROC requests (they still can't approve, deny, edit, cancel, or assign
    coverage for them — every one of those checks uses _scope_types).
    """
    types = list(_scope_types(profile))
    if (profile is not None and profile.is_physician_admin
            and profile.scope == 'psa' and 'regular' not in types):
        types.append('regular')
    return types


def _can_modify_time_off(profile, req):
    """Who may edit/cancel a time-off request.

    - Full admins: any request.
    - Approvers (physician administrators): any request for a physician in their scope.
    - Everyone else: only PENDING requests for physicians in their scope.
    """
    if profile is None:
        return False
    if profile.is_admin:
        return True
    if req.physician.physician_type not in _scope_types(profile):
        return False
    if profile.can_approve_time_off:
        return True
    return req.status == 'pending'


@admin_required
def dashboard(request):
    today = date.today()
    # Vacation/CME balances run on the fiscal year (Nov 1 - Oct 31, resets Nov 1)
    year = _int_param(request, 'year', current_fiscal_year())
    fy_start, fy_end = fiscal_year_range(year)
    # Locum cost figures stay on the calendar year
    cost_year = _int_param(request, 'cost_year', current_locum_fiscal_year())
    # Locum cost view: 'occurred' (default) counts only assignments dated
    # today or earlier; 'all' also includes coverage scheduled for the future.
    cost_view = request.GET.get('cost_view', 'occurred')
    if cost_view not in ('occurred', 'all'):
        cost_view = 'occurred'
    cost_through = today if cost_view == 'occurred' else None

    regular_physicians = Physician.objects.filter(is_active=True, physician_type='regular')
    locum_physicians = Physician.objects.filter(is_active=True, physician_type='locum')

    todays_coverage = CoverageAssignment.objects.filter(
        date=today, no_coverage_needed=False
    ).select_related('clinic', 'covering_physician', 'covered_physician')

    # Day-level aware: only count physicians whose specific day is approved.
    # `_approved_on` falls back to the request-level status for legacy
    # requests that have no per-day rows yet.
    out_today = [
        r for r in TimeOffRequest.objects.filter(
            status='approved', start_date__lte=today, end_date__gte=today
        ).select_related('physician').prefetch_related('days')
        if _is_approved_on(r, today)
    ]

    upcoming = [
        r for r in TimeOffRequest.objects.filter(
            status='approved', start_date__gte=today,
            start_date__lte=today + timedelta(days=30)
        ).select_related('physician').prefetch_related('days').order_by('start_date')
        if r.approved_workdays()
    ][:10]

    # A partially-approved request rolls up to 'approved' but may still have
    # pending days — keep it on the pending list until every day is decided.
    pending = TimeOffRequest.objects.filter(
        Q(status='pending') | Q(days__status='pending')
    ).exclude(status__in=['cancelled', 'denied']).select_related(
        'physician').distinct().order_by('start_date')

    # Vacation summaries for regular physicians only
    physician_summaries = []
    for p in regular_physicians:
        physician_summaries.append({
            'physician': p,
            'days_taken': p.days_taken(year),
            'days_pending': p.days_pending(year),
            'days_remaining': p.days_remaining(year),
            'total': p.total_vacation_days,
            'cme_taken': p.cme_days_taken(year),
            'cme_pending': p.cme_days_pending(year),
            'cme_remaining': p.cme_days_remaining(year),
            'cme_total': p.total_cme_days,
        })

    # Locum cost summary for the year
    locum_summaries = []
    total_locum_cost = Decimal('0.00')
    total_locum_hours = 0
    for p in locum_physicians:
        hours = p.total_coverage_hours(cost_year, through=cost_through)
        cost = p.total_coverage_cost(cost_year, through=cost_through)
        total_locum_cost += cost
        total_locum_hours += hours
        locum_summaries.append({
            'physician': p,
            'hours': hours,
            'cost': cost,
        })

    is_admin = getattr(getattr(request.user, 'profile', None), 'is_admin', False)

    context = {
        'year': year,
        'fy_start': fy_start,      
        'fy_end': fy_end,         
        'cost_year': cost_year,
        'cost_view': cost_view,
        'today': today,
        'regular_physicians': regular_physicians,
        'locum_physicians': locum_physicians,
        'todays_coverage': todays_coverage,
        'out_today': out_today,
        'upcoming': upcoming,
        'pending': pending,
        'physician_summaries': physician_summaries,
        'locum_summaries': locum_summaries if is_admin else [],
        'total_locum_cost': total_locum_cost if is_admin else None,
        'total_locum_hours': total_locum_hours if is_admin else None,
        'is_admin': is_admin,
    }
    return render(request, 'coverage_tracker/dashboard.html', context)


@admin_required
def physician_list(request):
    physician_type = request.GET.get('type', 'regular')
    sub_tab = request.GET.get('sub', 'list')  # 'list' or 'coverage_days' for PSA
    if physician_type == 'locum':
        # Locum cost totals run on the locum fiscal year (Oct 1 - Sep 30)
        year = _int_param(request, 'year', current_locum_fiscal_year())
    else:
        year = _int_param(request, 'year', current_fiscal_year())
    physicians = Physician.objects.filter(is_active=True, physician_type=physician_type)

    summaries = []
    for p in physicians:
        if p.is_regular:
            summaries.append({
                'physician': p,
                'days_taken': p.days_taken(year),
                'days_pending': p.days_pending(year),
                'days_remaining': p.days_remaining(year),
                'total': p.total_vacation_days,
                'clinics': p.assigned_clinics.filter(is_active=True),
                'cme_taken': p.cme_days_taken(year),
                'cme_pending': p.cme_days_pending(year),
                'cme_remaining': p.cme_days_remaining(year),
                'cme_total': p.total_cme_days,
            })
        elif p.is_psa:
            summaries.append({
                'physician': p,
                'days_taken': p.days_taken(year),
                'days_pending': p.days_pending(year),
                'days_remaining': p.days_remaining(year),
                'total': p.total_vacation_days,
                'cme_taken': p.cme_days_taken(year),
                'cme_pending': p.cme_days_pending(year),
                'cme_remaining': p.cme_days_remaining(year),
                'cme_total': p.total_cme_days,
                'clinics': p.assigned_clinics.filter(is_active=True),
                'requested_days': p.requested_coverage_days(year),
            })
        else:
            summaries.append({
                'physician': p,
                'days': p.total_coverage_days(year),
                'hours': p.total_coverage_hours(year),
                'cost': p.total_coverage_cost(year),
                'clinics': [],
            })

         

    # For PSA coverage_days sub-tab, gather per-physician coverage request data
    psa_coverage_data = []
    if physician_type == 'psa' and sub_tab == 'coverage_days':
        for s in summaries:
            requests = CoverageRequest.objects.filter(
                physician=s['physician'], requested_date__year=year
            ).order_by('requested_date')
            psa_coverage_data.append({
                'physician': s['physician'],
                'requests': requests,
                'total': requests.count(),
            })

    is_admin = getattr(getattr(request.user, 'profile', None), 'is_admin', False)

    # Physicians cannot view the locum tab at all
    if physician_type == 'locum' and not is_admin:
        from django.http import HttpResponseForbidden
        messages.error(request, 'You do not have permission to view locum physician details.')
        return redirect('physician_list')

    return render(request, 'coverage_tracker/physician_list.html', {
        'summaries': summaries,
        'year': year,
        'physician_type': physician_type,
        'sub_tab': sub_tab,
        'psa_coverage_data': psa_coverage_data,
        'is_admin': is_admin,
    })


@admin_required
def physician_detail(request, pk):
    physician = get_object_or_404(Physician, pk=pk)
    if physician.is_regular or physician.is_psa:
        year = _int_param(request, 'year', current_fiscal_year())
    else:
        # Locum cost totals run on the locum fiscal year (Oct 1 - Sep 30)
        year = _int_param(request, 'year', current_locum_fiscal_year())
    # Cancelled requests are hidden from the physician's Time Off History
    time_off_requests = (
        TimeOffRequest.objects.filter(physician=physician)
        .exclude(status='cancelled')
        .order_by('-start_date')
    )
    coverage = CoverageAssignment.objects.filter(
        covering_physician=physician
    ).order_by('-date').select_related('clinic', 'covered_physician')
    availability = PhysicianAvailability.objects.filter(
        physician=physician, date__gte=date.today()
    ).order_by('date')[:30]

    # Cost breakdown for locums
    # Cost breakdown for locums (locum fiscal year: Oct 1 - Sep 30)
    locum_fy_start, locum_fy_end = locum_fiscal_year_range(year)
    coverage_this_year = CoverageAssignment.objects.filter(
        covering_physician=physician,
        date__gte=locum_fy_start, date__lte=locum_fy_end,
    ).select_related('clinic', 'covered_physician').order_by('date')
    # Locum detail also lists next year's assignments so upcoming bookings
    # (e.g. January dates entered in December) are visible alongside the
    # current year's.
    next_year = year + 1
    next_fy_start, next_fy_end = locum_fiscal_year_range(next_year)
    coverage_next_year = CoverageAssignment.objects.filter(
        covering_physician=physician,
        date__gte=next_fy_start, date__lte=next_fy_end,
    ).select_related('clinic', 'covered_physician').order_by('date')

    is_regular_like = physician.is_regular or physician.is_psa

    context = {
        'physician': physician,
        'year': year,
        'days_taken': physician.days_taken(year) if is_regular_like else None,
        'days_remaining': physician.days_remaining(year) if is_regular_like else None,
        'days_pending': physician.days_pending(year) if is_regular_like else None,
        'cme_taken': physician.cme_days_taken(year) if is_regular_like else None,
        'cme_remaining': physician.cme_days_remaining(year) if is_regular_like else None,
        'cme_pending': physician.cme_days_pending(year) if is_regular_like else None,
        'coverage_hours': physician.total_coverage_hours(year) if physician.is_locum else None,
        'coverage_cost': physician.total_coverage_cost(year) if physician.is_locum else None,
        'assigned_clinics': physician.assigned_clinics.all() if is_regular_like else [],
        'weekly_schedule': physician.weekly_schedule_display() if is_regular_like else [],
        'has_weekly_schedule': physician.has_weekly_schedule() if is_regular_like else False,
        'time_off_requests': time_off_requests,
        'coverage': coverage[:20],
        'coverage_this_year': coverage_this_year,
        'next_year': next_year,
        'coverage_next_year': coverage_next_year,
        'availability': availability,
    }
    return render(request, 'coverage_tracker/physician_detail.html', context)


@admin_required
def physician_schedule(request, pk):
    """Edit an NROC/PSA physician's recurring weekly clinic grid.

    Each weekday has an AM slot and a PM slot, each of which can point at a
    different clinic (or be left unscheduled), so half-day split assignments
    like 'Monday morning at Midtown, Monday afternoon at Duluth' are supported.
    """
    physician = get_object_or_404(
        Physician, pk=pk, physician_type__in=['regular', 'psa'])
    if request.method == 'POST':
        form = WeeklyScheduleForm(request.POST, physician=physician)
        if form.is_valid():
            form.save()
            messages.success(request, f'Weekly clinic schedule updated for {physician}.')
            return redirect('physician_detail', pk=pk)
    else:
        form = WeeklyScheduleForm(physician=physician)
    return render(request, 'coverage_tracker/physician_schedule.html', {
        'physician': physician,
        'form': form,
    })


@admin_required
def add_physician(request):
    if request.method == 'POST':
        form = PhysicianForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Physician added successfully.')
            return redirect('physician_list')
    else:
        ptype = request.GET.get('type', 'regular')
        form = PhysicianForm(initial={'physician_type': ptype})
    return render(request, 'coverage_tracker/form_page.html', {
        'form': form, 'title': 'Add Physician', 'back_url': 'physician_list'
    })


@admin_required
def edit_physician(request, pk):
    physician = get_object_or_404(Physician, pk=pk)
    if request.method == 'POST':
        form = PhysicianForm(request.POST, instance=physician)
        if form.is_valid():
            form.save()
            messages.success(request, 'Physician updated.')
            return redirect('physician_detail', pk=pk)
    else:
        form = PhysicianForm(instance=physician)
    return render(request, 'coverage_tracker/form_page.html', {
        'form': form, 'title': f'Edit {physician}', 'back_url': 'physician_list'
    })

@admin_required
def delete_physician(request, pk):
    """
    Delete a physician. If the physician has historical records (time-off
    requests or coverage assignments), we soft-delete by setting is_active=False
    to preserve history. Only physicians with no records are hard-deleted.
    """
    physician = get_object_or_404(Physician, pk=pk)

    if request.method != 'POST':
        # Don't support GET-based deletion — redirect back
        return redirect('physician_detail', pk=pk)

    has_time_off = TimeOffRequest.objects.filter(physician=physician).exists()
    has_coverage = (
        CoverageAssignment.objects.filter(covering_physician=physician).exists()
        or CoverageAssignment.objects.filter(covered_physician=physician).exists()
    )

    name = str(physician)

    if has_time_off or has_coverage:
        # Soft delete — preserve history
        physician.is_active = False
        physician.save()
        messages.success(
            request,
            f'{name} has historical records and was deactivated (hidden from lists). '
            f'Use "Force delete" in the admin to permanently remove.'
        )
    else:
        physician.delete()
        messages.success(request, f'{name} was deleted.')

    return redirect('physician_list')

@login_required_custom
def time_off_list(request):
    profile = getattr(request.user, 'profile', None)
    is_admin = bool(profile and profile.is_admin)
    is_physician_admin = bool(profile and profile.is_physician_admin)
    is_nursing = bool(profile and profile.is_nursing)
    can_approve = bool(profile and profile.can_approve_time_off)
    status = request.GET.get('status', '')
    physician_id = request.GET.get('physician', '')
    qs = TimeOffRequest.objects.select_related('physician').prefetch_related(
        'days').order_by('-start_date')

    # Full admins see everything (with optional filters); physician admins and
    # physicians see all pending + approved requests across the team.
    viewer_scope = profile.scope if profile else 'nroc'
    # 'nroc' here maps to the DB value 'regular' on Physician.physician_type.

    if is_admin:
        if status == 'pending':
            # Include partially-approved requests that still have pending days
            qs = qs.filter(days__status='pending').exclude(
                status__in=['cancelled', 'denied']).distinct()
        elif status:
            qs = qs.filter(status=status)
        if physician_id:
            qs = qs.filter(physician_id=physician_id)
    elif is_nursing:
        # Clinical logins see APPROVED time off only, for both NROC and PSA
        # physicians (read-only — the nursing gate blocks add/edit/cancel URLs).
        qs = qs.filter(status='approved',
                       physician__physician_type__in=['regular', 'psa'])
        if physician_id:
            qs = qs.filter(physician_id=physician_id)
    else:
        qs = qs.filter(status__in=['pending', 'approved'])
        # Includes NROC (view-only) for PSA physician administrators
        allowed_types = _view_types(profile)
        if allowed_types:
            qs = qs.filter(physician__physician_type__in=allowed_types)
        else:
            qs = qs.none()
        if physician_id:
            qs = qs.filter(physician_id=physician_id)

    # Physician-filter dropdown, scoped to what this login is allowed to see:
    # admins and nursing span both groups; NROC-scoped logins get NROC
    # physicians only, PSA-scoped logins get PSA only — except PSA physician
    # administrators, who also see NROC (view-only).
    if is_admin or is_nursing:
        filter_types = ['regular', 'psa']
    else:
        filter_types = _view_types(profile)
    # Types this login may approve/deny/assign coverage for. Requests outside
    # it (NROC rows for a PSA physician admin) render read-only.
    act_types = _scope_types(profile)
    physicians = Physician.objects.filter(
        is_active=True, physician_type__in=filter_types)

    # Resolve the logged-in user's physician record (used to mark their own requests)
    viewer_physician = profile.physician if profile else None

    # Attach coverage + per-day info to each request
    enriched_requests = []
    for req in qs:
        coverage = None
        coverage_status = None
        assignments_by_date = {}
        if req.status == 'approved':
            assignments = CoverageAssignment.objects.filter(
                covered_physician=req.physician,
                date__gte=req.start_date,
                date__lte=req.end_date,
            ).select_related('covering_physician', 'clinic').order_by('date')
            assignments_by_date = {a.date: a for a in assignments}
            covered_dates = set(assignments_by_date)
            # Coverage completeness is judged against the APPROVED days only
            all_dates_count = len(req.approved_workdays()) or req.duration_days
            if assignments:
                if len(covered_dates) >= all_dates_count:
                    coverage_status = 'full'
                else:
                    coverage_status = 'partial'
            else:
                coverage_status = 'none'
            # Get unique locums
            locum_names = list({a.covering_physician for a in assignments if a.covering_physician_id})
            coverage = locum_names

        # Per-day rows (approve/deny each day individually)
        day_details = []
        if req.status in ('pending', 'approved'):
            day_rows = list(req.days.all())
            if not day_rows:
                # Legacy request created before per-day approval — build rows now
                req.ensure_day_rows()
                day_rows = list(req.days.all())
            for day in day_rows:
                a = assignments_by_date.get(day.date)
                day_details.append({
                    'day': day,
                    'assignment': a,
                    'locum': a.covering_physician if (a and a.covering_physician_id) else None,
                    'no_coverage': bool(a and a.no_coverage_needed),
                })
        enriched_requests.append({
            'req': req,
            'coverage': coverage,
            'coverage_status': coverage_status,
            'is_own': viewer_physician is not None and req.physician_id == viewer_physician.pk,
            'day_details': day_details,
            'has_pending_days': any(d['day'].status == 'pending' for d in day_details),
            'can_act': can_approve and req.physician.physician_type in act_types,
        })

    # Locum-assignment popup: opened right after a day is approved
    # (?assign_req=<TimeOffRequest pk>), or from a day row's "+ Locum" link.
    # The popup covers the WHOLE request: one row per approved day, saved and
    # emailed as a group — even when only some of the days are approved so far.
    assign_req_ctx = None
    assign_req_id = request.GET.get('assign_req')
    if assign_req_id and can_approve:
        try:
            popup_req = TimeOffRequest.objects.select_related('physician').get(
                pk=int(assign_req_id))
        except (TimeOffRequest.DoesNotExist, ValueError, TypeError):
            popup_req = None
        if (popup_req is not None
                and popup_req.physician.physician_type not in act_types):
            popup_req = None  # view-only for this login — no assignment popup
        if popup_req is not None and popup_req.status != 'cancelled':
            popup_req.ensure_day_rows()
            approved_days = list(popup_req.days.filter(
                status='approved').order_by('date'))
            if approved_days:
                all_locums = Physician.objects.filter(
                    is_active=True, physician_type='locum')
                existing_map = {
                    a.date: a
                    for a in CoverageAssignment.objects.filter(
                        covered_physician=popup_req.physician,
                        date__in=[d.date for d in approved_days],
                    ).select_related('covering_physician', 'clinic')
                }
                physician_clinics = list(
                    popup_req.physician.assigned_clinics.filter(is_active=True))
                fallback_clinic = physician_clinics[0] if physician_clinics else None
                day_rows = []
                for d in approved_days:
                    existing = existing_map.get(d.date)
                    day_rows.append({
                        'day': d,
                        'existing': existing,
                        'default_clinic': existing.clinic if existing else fallback_clinic,
                        'locum_options': _build_day_locum_data(
                            all_locums, d.date,
                            current_covered_physician=popup_req.physician),
                    })
                assign_req_ctx = {
                    'req': popup_req,
                    'day_rows': day_rows,
                    'clinics': Clinic.objects.filter(is_active=True),
                    'denied_days': [d.date for d in popup_req.days.all()
                                    if d.status == 'denied'],
                    'pending_days': [d.date for d in popup_req.days.all()
                                     if d.status == 'pending'],
                }

    return render(request, 'coverage_tracker/time_off_list.html', {
        'enriched_requests': enriched_requests,
        'physicians': physicians,
        'status_filter': status,
        'physician_filter': physician_id,
        'is_admin': is_admin,
        'is_physician_admin': is_physician_admin,
        'is_nursing': is_nursing,
        'can_approve': can_approve,
        'show_group_badge': is_nursing or len(filter_types) > 1,
        'assign_req_ctx': assign_req_ctx,
    })

def _on_call_weekends_for_physicians(physician_qs):
    """Build a JSON-serializable dict of upcoming on-call weekends per physician.

    Used by the time-off form's client-side warning: if a vacation ends on
    the day before, or starts on the day after, one of the physician's
    on-call shifts (Mon–Sun), the form pops a confirm() dialog before submitting.

    Returns {physician_id (str): [monday_iso, ...]}. Includes the current
    in-progress week (Monday up to six days back) plus everything onward —
    past shifts can't conflict with a new
    """
    today = timezone.now().date()
    entries = OnCallSchedule.objects.filter(
        physician__in=physician_qs,
        weekend_start_date__gte=today - timedelta(days=6),
    ).values_list('physician_id', 'weekend_start_date')


    result = {}
    for pid, mon in entries:
        result.setdefault(str(pid), []).append(mon.isoformat())
   

def _oncall_conflicts_for_request(physician, start_date, end_date):
    """Detect on-call duty that collides with a proposed time-off window.

    Flags an on-call day that lands on:
      * the day BEFORE the time off begins,
      * the day AFTER the time off ends, or
      * any day DURING the time off (start_date .. end_date inclusive).

    Each OnCallSchedule row covers a full week — Monday
    (`weekend_start_date`) through the following Sunday — so every entry
    contributes seven candidate on-call days. A shift conflicts when any
    of those days falls inside the window [start_date - 1, end_date + 1].

    Returns a list of human-readable warning strings (empty when there is
    no conflict), suitable for showing in a click-through warning box.
    """
    if not (physician and start_date and end_date):
        return []

    window_start = start_date - timedelta(days=1)
    window_end = end_date + timedelta(days=1)

    # Filter generously by Saturday date (one extra day on the low side so a
    # Saturday sitting just before the window can still contribute its
    # Sunday), then classify each candidate day precisely below.
    entries = OnCallSchedule.objects.filter(
        physician=physician,
        weekend_start_date__gte=window_start - timedelta(days=6),
        weekend_start_date__lte=window_end,
    ).order_by('weekend_start_date')

    warnings = []
    for entry in entries:
        for offset in range(7):  # Monday .. Sunday
            on_call_day = entry.monday + timedelta(days=offset)
            if start_date <= on_call_day <= end_date:
                warnings.append(
                    f"{physician} is on call ({entry.get_group_display()}) on "
                    f"{on_call_day:%a, %b %d, %Y} — during the requested time off "
                    f"(on-call week of {entry.weekend_label})."
                )
    return warnings


def _group_admin_emails(physician):
    """Emails of the physician administrators responsible for this physician's group.

    An NROC physician's requests notify physician admins with scope 'nroc'
    (or 'all'); a PSA physician's notify scope 'psa' (or 'all'). Uses the
    admin login's email address, falling back to their linked physician
    record's email if the login has none.
    """
    if physician.is_regular:
        scopes = ('nroc', 'all')
    elif physician.is_psa:
        scopes = ('psa', 'all')
    else:
        return []
    emails = []
    admins = UserProfile.objects.filter(
        role='physician_admin', scope__in=scopes,
    ).select_related('user', 'physician')
    for prof in admins:
        addr = (prof.user.email or (prof.physician.email if prof.physician else '')).strip()
        if addr and addr not in emails:
            emails.append(addr)
    return emails


def _send_time_off_email(subject, body, extra_recipients=None):
    """Send a notification email to the time-off list.

    Controlled by two settings (physician_coverage/settings.py):
      - SEND_NOTIFICATION_EMAILS: master switch. False in development, so
        nothing is actually sent (the message prints to the console instead).
        Set to True on the production server.
      - TIME_OFF_NOTIFICATION_RECIPIENTS: list of addresses to notify.

    `extra_recipients` (e.g. the group's physician admin) are added on top
    of the settings list, deduplicated.

    Never raises — an email problem should never block the request itself.
    """
    recipients = list(getattr(settings, 'TIME_OFF_NOTIFICATION_RECIPIENTS', []))
    for addr in (extra_recipients or []):
        if addr not in recipients:
            recipients.append(addr)
    if not recipients:
        return
    try:
        email = EmailMessage(
            subject,
            body,
            settings.EMAIL_HOST_USER,
            recipients)

        if getattr(settings, 'SEND_NOTIFICATION_EMAILS', False):
            email.send()
            print('mail sent')
        else:
            # Dev mode: send through the console backend so you can preview
            # the message in the runserver window without emailing anyone.
            email.send()
            print('mail suppressed (SEND_NOTIFICATION_EMAILS is False) — printed above instead')
    except Exception as e:
        # Never let an email failure break the submission/approval
        print(f'time-off notification email failed: {e}')


def _clinics_for_request(req):
    """Unique clinic names the physician is scheduled to work at during the
    request's business days — i.e. the clinics that would need coverage.

    Uses the weekly schedule grid when the physician is managed by it
    (respecting any single-day reassignments in the window), and falls back
    to the legacy clinic affiliation list otherwise.
    """
    phys = req.physician
    days = req.workdays()
    if not days:
        return []

    names = []

    def add(clinic):
        if clinic is not None and clinic.name not in names:
            names.append(clinic.name)

    # Single-day location overrides inside the window
    reassigned = {}
    for r in DayReassignment.objects.filter(
            physician=phys, date__in=days).select_related('clinic'):
        reassigned.setdefault(r.date, []).append(r)

    if phys.has_weekly_schedule():
        weekly = {}  # weekday -> {session: clinic}
        for row in phys.clinic_schedule.select_related('clinic'):
            weekly.setdefault(row.day_of_week, {})[row.session] = row.clinic
        for d in days:
            overrides = reassigned.get(d, [])
            full = next((r for r in overrides if r.session == 'full'), None)
            if full:
                add(full.clinic)
                continue
            sessions = dict(weekly.get(d.weekday(), {}))
            for r in overrides:
                sessions[r.session] = r.clinic
            add(sessions.get('am'))
            add(sessions.get('pm'))
    else:
        for d in days:
            for r in reassigned.get(d, []):
                add(r.clinic)
        for clinic in phys.assigned_clinics.filter(is_active=True):
            add(clinic)

    return names


def _time_off_request_lines(req):
    """The core facts of a request, shared by all time-off emails."""
    group = 'NROC' if req.physician.is_regular else ('PSA' if req.physician.is_psa else 'Locum')
    lines = (
        f"Physician:  Dr. {req.physician.first_name} {req.physician.last_name} ({group})\n"
        f"Type:       {req.get_request_type_display()}\n"
        f"Dates:      {req.start_date:%b %d, %Y} – {req.end_date:%b %d, %Y}\n"
        f"Work days:  {req.duration_days}\n"
    )
    clinics = _clinics_for_request(req)
    if clinics:
        lines += f"Clinics:    {', '.join(clinics)}\n"
    if req.notes:
        lines += f"Notes:      {req.notes}\n"
    return lines


def _notify_time_off_submitted(req, submitted_by=None):
    """Email the notification list when a new time-off request is submitted."""
    body = (
        "A new time off request has been submitted.\n\n"
        + _time_off_request_lines(req)
        + "Status:     Pending approval\n"
    )
    if submitted_by:
        body += f"\nSubmitted by: {submitted_by}\n"
    _send_time_off_email(
        f"New Time Off Request — Dr. {req.physician.last_name} "
        f"({req.start_date:%b %d} – {req.end_date:%b %d})",
        body,
        extra_recipients=_group_admin_emails(req.physician))


def _notify_locum_assigned(assignments, assigned_by=None, covered_physician=None):
    """Email the main notification list when locum coverage is assigned.

    `assignments` is a list of CoverageAssignment rows. Rows without a
    covering locum (e.g. 'no coverage needed' markers) are ignored; if
    nothing is left, no email is sent. One summary email covers the whole
    save, listing each day with its locum and clinic.
    """
    assignments = [a for a in assignments if a.covering_physician_id]
    if not assignments:
        return
    assignments = sorted(assignments, key=lambda a: a.date)

    day_lines = ''
    for a in assignments:
        line = (f"{a.date:%a, %b %d, %Y}:  "
                f"Dr. {a.covering_physician.first_name} {a.covering_physician.last_name} "
                f"at {a.clinic.name}")
        if a.covered_physician_id:
            line += f" (covering Dr. {a.covered_physician.last_name})"
        if a.hours is not None:
            line += f" — {a.hours} hrs"
        day_lines += line + "\n"

    locums = {a.covering_physician_id: a.covering_physician for a in assignments}
    if len(locums) == 1:
        locum = next(iter(locums.values()))
        who = f"Dr. {locum.first_name} {locum.last_name}"
    else:
        who = f"{len(locums)} locums"

    clinic_names = []
    for a in assignments:
        if a.clinic and a.clinic.name not in clinic_names:
            clinic_names.append(a.clinic.name)

    body = "Locum coverage has been assigned.\n\n"
    if covered_physician is not None:
        body += (f"Covering for: Dr. {covered_physician.first_name} "
                 f"{covered_physician.last_name}\n")
    body += f"Clinics:      {', '.join(clinic_names)}\n\n"
    body += day_lines
    if assigned_by:
        body += f"\nAssigned by: {assigned_by}\n"

    n = len(assignments)
    _send_time_off_email(
        f"Locum Assigned — {who} ({n} day{'s' if n != 1 else ''})",
        body)


def _notify_group_coverage(req, assigned_by=None):
    """Email the main notification list after the group locum-assignment popup
    is submitted for a time-off request.

    ONE email for the whole submission, covering every APPROVED day of the
    request — even when only some of the days have been approved so far.
    Each approved day is listed with its covering locum (clinic, hours,
    agency) or flagged as not yet covered; denied days and days still
    awaiting a decision are called out separately so the group always has
    the full picture of the request.
    """
    approved_days = list(req.days.filter(status='approved').order_by('date'))
    if not approved_days:
        return
    coverage = {
        a.date: a
        for a in CoverageAssignment.objects.filter(
            covered_physician=req.physician,
            date__in=[d.date for d in approved_days],
        ).select_related('covering_physician', 'clinic')
    }

    body = (
        "Time off has been approved and locum coverage has been submitted.\n\n"
        + _time_off_request_lines(req)
        + f"\nApproved days & coverage ({len(approved_days)} of "
        f"{req.duration_days} day{'s' if req.duration_days != 1 else ''}):\n"
    )
    covering_locums = []
    for d in approved_days:
        a = coverage.get(d.date)
        line = f"  {d.date:%a, %b %d, %Y}:  "
        if a and a.covering_physician_id:
            locum = a.covering_physician
            line += f"Dr. {locum.first_name} {locum.last_name} at {a.clinic.name}"
            if a.hours is not None:
                line += f" — {a.hours} hrs"
            if locum.agency:
                line += f" ({locum.agency})"
            if locum.pk not in [l.pk for l in covering_locums]:
                covering_locums.append(locum)
        elif a and a.no_coverage_needed:
            line += f"no coverage needed ({a.no_coverage_reason})"
        else:
            line += "no locum assigned yet"
        body += line + "\n"

    denied = [d.date for d in req.days.all() if d.status == 'denied']
    still_pending = req.pending_workdays()
    if denied:
        body += ("\nDenied:            "
                 + ', '.join(f"{d:%b %d}" for d in sorted(denied)) + "\n")
    if still_pending:
        body += ((("Awaiting decision: ") if denied else "\nAwaiting decision: ")
                 + ', '.join(f"{d:%b %d}" for d in still_pending) + "\n")

    if assigned_by:
        body += f"\nSubmitted by: {assigned_by}\n"

    if len(covering_locums) == 1:
        who = f"Dr. {covering_locums[0].last_name} covering"
    elif covering_locums:
        who = f"{len(covering_locums)} locums covering"
    else:
        who = "no locum assigned yet"
    n = len(approved_days)
    _send_time_off_email(
        f"Time Off Approved & Covered — Dr. {req.physician.last_name} "
        f"({req.start_date:%b %d} – {req.end_date:%b %d}): "
        f"{n} day{'s' if n != 1 else ''} approved, {who}",
        body)


def _notify_time_off_decision(req, decision, decided_by=None):
    """Email the notification list when a request is approved or denied.

    `decision` is 'approved' or 'denied' — both the subject line and the body
    state clearly which one it is.
    """
    label = 'Approved' if decision == 'approved' else 'Denied'
    body = (
        f"A time off request has been {label.upper()}.\n\n"
        + _time_off_request_lines(req)
        + f"Status:     {label}\n"
    )
    if decided_by:
        body += f"\n{label} by: {decided_by}\n"
    _send_time_off_email(
        f"Time Off {label} — Dr. {req.physician.last_name} "
        f"({req.start_date:%b %d} – {req.end_date:%b %d})",
        body)


@login_required_custom
def add_time_off(request):
    profile = getattr(request.user, 'profile', None)
    is_admin = bool(profile and profile.is_admin)
    viewer_scope = profile.scope if profile else 'nroc'

    # Which physician types may this login submit for?
    allowed_types = SCOPE_TO_TYPE.get(viewer_scope, ['regular', 'psa']) if not is_admin else ['regular', 'psa']

    def restrict_queryset(form):
        form.fields['physician'].queryset = Physician.objects.filter(
            is_active=True, physician_type__in=allowed_types,
        ).order_by('last_name', 'first_name')

    if request.method == 'POST':
        form = TimeOffRequestForm(request.POST)
        # Status is always pending for new requests — remove from form
        form.fields.pop('status', None)
        restrict_queryset(form)
        if form.is_valid():
            req = form.save(commit=False)
            # Never let a non-admin submit for a physician outside their scope
            if not is_admin and req.physician.physician_type not in allowed_types:
                messages.error(request, 'You can only submit time off for physicians in your group.')
                return redirect('time_off_list')
            
            acknowledged = request.POST.get('acknowledge_oncall') == '1'
            oncall_warnings = _oncall_conflicts_for_request(
                req.physician, req.start_date, req.end_date
            )

            if oncall_warnings and not acknowledged:
                return render(request, 'coverage_tracker/form_page.html', {
                    'form': form, 'title': 'Request Time Off', 'back_url': 'time_off_list',
                    'on_call_weekends_by_physician': _on_call_weekends_for_physicians(
                        form.fields['physician'].queryset
                    ),
                    'oncall_warnings': oncall_warnings,
                })
            
            req.status = 'pending'
            req.save()
            req.ensure_day_rows()
            _notify_time_off_submitted(
                req,
                submitted_by=request.user.get_full_name() or request.user.username,
            )
            messages.success(request, 'Time off request submitted.')
            return redirect('time_off_list')
    else:
        physician_id = request.GET.get('physician')
        initial = {'physician': physician_id} if physician_id and is_admin else {}
        form = TimeOffRequestForm(initial=initial)

    # Status is always pending for new requests — hide on render
    form.fields.pop('status', None)
    restrict_queryset(form)

    return render(request, 'coverage_tracker/form_page.html', {
        'form': form, 'title': 'Request Time Off', 'back_url': 'time_off_list',
        'on_call_weekends_by_physician': _on_call_weekends_for_physicians(
            form.fields['physician'].queryset
        ),
    })


def _remove_coverage_for_request(req):
    """Delete all CoverageAssignments linked to this time-off request's physician and date range."""
    deleted_qs = CoverageAssignment.objects.filter(
        covered_physician=req.physician,
        date__gte=req.start_date,
        date__lte=req.end_date,
    )
    count = deleted_qs.count()
    deleted_qs.delete()
    return count


@login_required_custom
def edit_time_off(request, pk):
    req = get_object_or_404(TimeOffRequest, pk=pk)
    profile = getattr(request.user, 'profile', None)

    # Permission: admins anything; approvers anything in scope;
    # everyone else only pending requests in their scope.
    if not _can_modify_time_off(profile, req):
        messages.error(request, 'You do not have permission to edit that request.')
        return redirect('time_off_list')

    can_set_status = bool(profile and profile.can_approve_time_off)
    old_status = req.status

    def prepare(form):
        """Only approvers may change status; everyone else gets the field removed.
        Non-admins may only pick physicians inside their own scope (mirrors
        add_time_off), so a request can't be reassigned across groups."""
        if not can_set_status:
            form.fields.pop('status', None)
        if not (profile and profile.is_admin):
            form.fields['physician'].queryset = form.fields['physician'].queryset.filter(
                physician_type__in=_scope_types(profile)
            )
        return form

    if request.method == 'POST':
        form = prepare(TimeOffRequestForm(request.POST, instance=req))
        if form.is_valid():
            # On-call conflict check (skip for requests being cancelled/denied,
            # where an on-call collision no longer matters). Show a warning the
            # user can click through by re-submitting with acknowledgement.
            candidate = form.save(commit=False)
            acknowledged = request.POST.get('acknowledge_oncall') == '1'
            oncall_warnings = []
            if candidate.status not in ('cancelled', 'denied'):
                oncall_warnings = _oncall_conflicts_for_request(
                    candidate.physician, candidate.start_date, candidate.end_date
                )
            if oncall_warnings and not acknowledged:
                return render(request, 'coverage_tracker/form_page.html', {
                    'form': form, 'title': 'Edit Time Off Request', 'back_url': 'time_off_list',
                    'on_call_weekends_by_physician': _on_call_weekends_for_physicians(
                        form.fields['physician'].queryset
                    ),
                    'oncall_warnings': oncall_warnings,
                })
            updated = form.save()
            # Keep per-day rows in sync with the (possibly changed) date range,
            # and cascade a request-level status change down to every day.
            updated.ensure_day_rows()
            if updated.status != old_status and updated.status in ('pending', 'approved', 'denied'):
                updated.days.update(
                    status=updated.status,
                    decided_by=(request.user.get_full_name() or request.user.username)
                    if updated.status in ('approved', 'denied') else '',
                    decided_at=timezone.now() if updated.status in ('approved', 'denied') else None,
                )
            # If an edit flipped the status to approved or denied, notify the email list too
            if updated.status in ('approved', 'denied') and old_status != updated.status:
                _notify_time_off_decision(
                    updated, updated.status,
                    decided_by=request.user.get_full_name() or request.user.username,
                )
            # If status changed TO cancelled or denied, remove coverage assignments
            if updated.status in ('cancelled', 'denied') and old_status not in ('cancelled', 'denied'):
                removed = _remove_coverage_for_request(updated)
                if removed:
                    messages.warning(
                        request,
                        f'Request {updated.status}. {removed} locum coverage assignment{"s" if removed != 1 else ""} removed.'
                    )
                else:
                    messages.success(request, f'Request {updated.status}.')
            else:
                messages.success(request, 'Request updated.')
            return redirect('time_off_list')
    else:
        form = prepare(TimeOffRequestForm(instance=req))
    return render(request, 'coverage_tracker/form_page.html', {
        'form': form, 'title': 'Edit Time Off Request', 'back_url': 'time_off_list',
        'on_call_weekends_by_physician': _on_call_weekends_for_physicians(
            form.fields['physician'].queryset
        ),
    })


@login_required_custom
def cancel_time_off(request, pk):
    """One-click cancellation: removes coverage assignments and sets status to cancelled.

    POST-only (state-changing). The request row is KEPT with status='cancelled'
    so history and the audit trail survive — it is never deleted here.
    """
    req = get_object_or_404(TimeOffRequest, pk=pk)

    if request.method != 'POST':
        return redirect('time_off_list')

    profile = getattr(request.user, 'profile', None)
    if not _can_modify_time_off(profile, req):
        messages.error(request, 'You do not have permission to cancel that request.')
        return redirect('time_off_list')

    if req.status == 'cancelled':
        messages.info(request, 'Request is already cancelled.')
        return redirect('time_off_list')

    removed = _remove_coverage_for_request(req)
    req.status = 'cancelled'
    req.save()

    if removed:
        messages.warning(
            request,
            f'Time off for {req.physician} cancelled. '
            f'{removed} locum coverage assignment{"s" if removed != 1 else ""} removed.'
        )
    else:
        messages.success(request, f'Time off for {req.physician} cancelled.')
    return redirect('time_off_list')


@can_approve_required
def approve_time_off(request, pk):
    if request.method != 'POST':
        return redirect('time_off_list')
    req = get_object_or_404(TimeOffRequest, pk=pk)
    profile = getattr(request.user, 'profile', None)
    if not (profile and (profile.is_admin or req.physician.physician_type in _scope_types(profile))):
        messages.error(request, 'You can only approve requests for physicians in your group.')
        return redirect('time_off_list')
    already_approved = req.status == 'approved'
    req.status = 'approved'
    req.save()
    # Bulk approve = every remaining pending day is approved
    req.ensure_day_rows()
    req.days.filter(status='pending').update(
        status='approved',
        decided_by=request.user.get_full_name() or request.user.username,
        decided_at=timezone.now(),
    )
    # Guard the edge case where every day was already denied
    req.sync_status_from_days()
    if not already_approved:
        _notify_time_off_decision(
            req, 'approved',
            decided_by=request.user.get_full_name() or request.user.username,
        )
    messages.success(request, f'Approved time off for {req.physician}.')
    return redirect('time_off_list')


@can_approve_required
def deny_time_off(request, pk):
    if request.method != 'POST':
        return redirect('time_off_list')
    req = get_object_or_404(TimeOffRequest, pk=pk)
    profile = getattr(request.user, 'profile', None)
    if not (profile and (profile.is_admin or req.physician.physician_type in _scope_types(profile))):
        messages.error(request, 'You can only deny requests for physicians in your group.')
        return redirect('time_off_list')
    already_denied = req.status == 'denied'
    req.status = 'denied'
    req.save()
    # Bulk deny = every day is denied
    req.ensure_day_rows()
    req.days.exclude(status='denied').update(
        status='denied',
        decided_by=request.user.get_full_name() or request.user.username,
        decided_at=timezone.now(),
    )
    if not already_denied:
        _notify_time_off_decision(
            req, 'denied',
            decided_by=request.user.get_full_name() or request.user.username,
        )
    messages.warning(request, f'Denied time off for {req.physician}.')
    return redirect('time_off_list')


@can_approve_required
def approve_time_off_day(request, pk):
    """Approve a single day of a time-off request.

    On success, redirects back to the list with ?assign_req=<request pk> so
    the group locum-assignment popup opens, listing every approved day of
    the request so far.
    """
    if request.method != 'POST':
        return redirect('time_off_list')
    day = get_object_or_404(
        TimeOffDay.objects.select_related('request__physician'), pk=pk)
    req = day.request
    profile = getattr(request.user, 'profile', None)
    if not (profile and (profile.is_admin or req.physician.physician_type in _scope_types(profile))):
        messages.error(request, 'You can only approve requests for physicians in your group.')
        return redirect('time_off_list')
    if req.status == 'cancelled':
        messages.error(request, 'That request has been cancelled.')
        return redirect('time_off_list')

    day.status = 'approved'
    day.decided_by = request.user.get_full_name() or request.user.username
    day.decided_at = timezone.now()
    day.save()
    req.sync_status_from_days()

    messages.success(
        request,
        f'Approved {day.date:%b %d} for {req.physician}. Assign locum coverage below.'
    )
    from django.urls import reverse
    return redirect(f"{reverse('time_off_list')}?assign_req={req.pk}")


@can_approve_required
def deny_time_off_day(request, pk):
    """Deny a single day of a time-off request (removes that day's coverage, if any)."""
    if request.method != 'POST':
        return redirect('time_off_list')
    day = get_object_or_404(
        TimeOffDay.objects.select_related('request__physician'), pk=pk)
    req = day.request
    profile = getattr(request.user, 'profile', None)
    if not (profile and (profile.is_admin or req.physician.physician_type in _scope_types(profile))):
        messages.error(request, 'You can only deny requests for physicians in your group.')
        return redirect('time_off_list')
    if req.status == 'cancelled':
        messages.error(request, 'That request has been cancelled.')
        return redirect('time_off_list')

    day.status = 'denied'
    day.decided_by = request.user.get_full_name() or request.user.username
    day.decided_at = timezone.now()
    day.save()
    # A denied day can't keep locum coverage
    removed, _ = CoverageAssignment.objects.filter(
        covered_physician=req.physician, date=day.date).delete()
    req.sync_status_from_days()

    msg = f'Denied {day.date:%b %d} for {req.physician}.'
    if removed:
        msg += ' Locum coverage for that day was removed.'
    messages.warning(request, msg)
    return redirect('time_off_list')


@can_approve_required
def assign_locums_group(request, pk):
    """Save the locums picked in the group popup for a time-off request —
    one submit covers every approved day — then send ONE email to the main
    notification group with the coverage for all approved days (noting any
    denied days and days still awaiting a decision).

    Days that are not approved are ignored even if form fields are posted
    for them. A day whose locum/clinic selects are both left blank is
    skipped (assign later); picking only one of the two is an error for
    that day but doesn't block the rest of the submission.
    """
    if request.method != 'POST':
        return redirect('time_off_list')
    req = get_object_or_404(
        TimeOffRequest.objects.select_related('physician'), pk=pk)

    if req.status == 'cancelled':
        messages.error(request, 'That request has been cancelled.')
        return redirect('time_off_list')

    approved_days = list(req.days.filter(status='approved').order_by('date'))
    if not approved_days:
        messages.error(request, 'No approved days yet — approve at least one day first.')
        return redirect('time_off_list')

    existing_map = {
        a.date: a
        for a in CoverageAssignment.objects.filter(
            covered_physician=req.physician,
            date__in=[d.date for d in approved_days],
        )
    }
    locums = {p.pk: p for p in Physician.objects.filter(
        is_active=True, physician_type='locum')}
    clinics = {c.pk: c for c in Clinic.objects.filter(is_active=True)}

    saved = 0
    errors = []
    for d in approved_days:
        key = d.date.strftime('%Y-%m-%d')
        locum_id = request.POST.get(f'locum_{key}')
        clinic_id = request.POST.get(f'clinic_{key}')
        hours_raw = (request.POST.get(f'hours_{key}') or '').strip()

        if not locum_id and not clinic_id:
            continue  # left blank — assign later
        if not locum_id or not clinic_id:
            errors.append(f'{d.date:%b %d}: pick both a locum and a clinic.')
            continue
        try:
            locum = locums.get(int(locum_id))
            clinic = clinics.get(int(clinic_id))
        except (ValueError, TypeError):
            continue
        if not locum or not clinic:
            continue

        try:
            hours_value = Decimal(hours_raw) if hours_raw else Decimal('8.00')
            if hours_value < 0:
                hours_value = Decimal('8.00')
        except (InvalidOperation, TypeError):
            hours_value = Decimal('8.00')

        existing = existing_map.get(d.date)
        if existing:
            existing.covering_physician = locum
            existing.clinic = clinic
            existing.hours = hours_value
            existing.no_coverage_needed = False
            existing.no_coverage_reason = ''
            existing.save()
        else:
            existing_map[d.date] = CoverageAssignment.objects.create(
                clinic=clinic,
                covering_physician=locum,
                covered_physician=req.physician,
                date=d.date,
                hours=hours_value,
                notes=f'Assigned for time off: {req.start_date} – {req.end_date}',
            )
        saved += 1

    for err in errors:
        messages.error(request, err)

    if saved:
        # ONE email for the whole submission, covering all approved days
        _notify_group_coverage(
            req,
            assigned_by=request.user.get_full_name() or request.user.username,
        )
        n_approved = len(approved_days)
        messages.success(
            request,
            f'Coverage saved for {saved} day(s). The notification group has '
            f'been emailed with all {n_approved} approved day(s) for {req.physician}.'
        )
    elif not errors:
        messages.info(request, 'No locums selected — nothing saved, no email sent.')
    return redirect('time_off_list')


def _staffing_base():
    """Prefetch the data needed to compute daily clinic staffing.

    Returns (clinics, slots, schedule_managed_ids): active clinics with their
    legacy physician affiliations, all weekly-schedule slots for active
    physicians, and the ids of every physician managed by the weekly grid.
    """
    clinics = list(
        Clinic.objects.filter(is_active=True).prefetch_related('regular_physicians')
    )
    slots = list(
        ClinicSchedule.objects.filter(physician__is_active=True)
        .select_related('physician', 'clinic')
    )
    schedule_managed_ids = set(
        ClinicSchedule.objects.values_list('physician_id', flat=True)
    )
    return clinics, slots, schedule_managed_ids


def _clinic_sessions_for_date(view_date, clinics, slots, schedule_managed_ids,
                              reassignments):
    """Effective staffing for one date, merging three layers:

    weekly schedule -> legacy full-week affiliation (physicians without a
    weekly grid) -> one-day reassignments on top.

    Returns (clinic_sessions, reassigned_slots) where clinic_sessions is
    {clinic_id: {physician: set of 'am'/'pm' sessions here}} and
    reassigned_slots is {(physician_id, session, clinic_id)} for badging.
    """
    weekday = view_date.weekday()
    effective = {}  # physician -> {'am': set of clinic_ids, 'pm': ...}

    def _sessions_for(p):
        return effective.setdefault(p, {'am': set(), 'pm': set()})

    for slot in slots:
        if slot.day_of_week == weekday:
            _sessions_for(slot.physician)[slot.session].add(slot.clinic_id)
    for clinic in clinics:
        for p in clinic.regular_physicians.all():
            if p.id not in schedule_managed_ids and p.is_active:
                sess = _sessions_for(p)
                sess['am'].add(clinic.id)
                sess['pm'].add(clinic.id)

    reassigned_slots = set()
    for r in reassignments:
        sess = _sessions_for(r.physician)
        override_sessions = ['am', 'pm'] if r.session == 'full' else [r.session]
        for s in override_sessions:
            sess[s] = {r.clinic_id}
            reassigned_slots.add((r.physician.id, s, r.clinic_id))

    clinic_sessions = {}
    for p, sess in effective.items():
        for s in ('am', 'pm'):
            for cid in sess[s]:
                clinic_sessions.setdefault(cid, {}).setdefault(p, set()).add(s)
    return clinic_sessions, reassigned_slots


def _session_label(sessions):
    return ('Full day' if sessions >= {'am', 'pm'}
            else ('AM' if 'am' in sessions else 'PM'))


@clinic_access_required
def clinic_list(request):
    selected_date = request.GET.get('date', str(date.today()))
    try:
        view_date = datetime.datetime.strptime(selected_date, '%Y-%m-%d').date()
    except ValueError:
        view_date = date.today()

    clinics = Clinic.objects.filter(is_active=True).prefetch_related('regular_physicians')

    # ── Who works where today? ────────────────────────────────────────────
    # Weekly schedule -> legacy affiliation fallback -> day reassignments.
    # (Shared with the monthly calendar; see _clinic_sessions_for_date.)
    clinics, slots, schedule_managed_ids = _staffing_base()
    reassignments = DayReassignment.objects.filter(
        date=view_date, physician__is_active=True,
    ).select_related('physician', 'clinic')
    clinic_sessions, reassigned_slots = _clinic_sessions_for_date(
        view_date, clinics, slots, schedule_managed_ids, reassignments)

    # Map each out physician to their approved time-off request so the
    # template can deep-link straight to that request's assignment page.
    out_reqs = {
        r.physician_id: r.pk
        for r in TimeOffRequest.objects.filter(
            status='approved', start_date__lte=view_date, end_date__gte=view_date
        ).prefetch_related('days')
        if _is_approved_on(r, view_date)
    }
    
    out_ids = set(out_reqs)
    # Physicians who already have locum coverage recorded for this date —
    # they should no longer get an "assign" form, but other out physicians
    # at the same clinic still should.
    covered_today_ids = set(
        CoverageAssignment.objects.filter(
            date=view_date, no_coverage_needed=False,
            covered_physician__isnull=False,
        ).values_list('covered_physician_id', flat=True)
    )


    # Out physicians whose absence was resolved as "no coverage needed".
    # They are still OUT (and must show as out, like on the calendar); the
    # marker only means nobody has to be found to cover them.
    no_cov_reasons = dict(
        CoverageAssignment.objects.filter(
            date=view_date, no_coverage_needed=True,
            covered_physician__isnull=False,
        ).values_list('covered_physician_id', 'no_coverage_reason')
    )
    no_cov_physician_ids = set(no_cov_reasons)
    listed_ids = set()   # everyone who appears under some clinic today

    clinic_data = []
    for clinic in clinics:
        assignments = CoverageAssignment.objects.filter(
            clinic=clinic, date=view_date, no_coverage_needed=False       # ← added
        ).select_related('covering_physician', 'covered_physician')
        # Staff for this clinic today (half-day aware; weekly schedule,
        # legacy affiliation, and day reassignments were merged above).
        staff_today = []
        for p, sessions in clinic_sessions.get(clinic.id, {}).items():
            staff_today.append({
                'physician': p,
                'label': 'Full day' if sessions >= {'am', 'pm'}
                         else ('AM' if 'am' in sessions else 'PM'),
                'is_out': p.id in out_ids,
                'no_coverage': p.id in out_ids and p.id in no_cov_physician_ids,
                'no_coverage_reason': no_cov_reasons.get(p.id) or '',
                'reassigned': any(
                    (p.id, s, clinic.id) in reassigned_slots for s in sessions
                ),
            })
        staff_today.sort(key=lambda s: (s['physician'].last_name,
                                        s['physician'].first_name))
        listed_ids.update(s['physician'].id for s in staff_today)
        # Out AND still needing a decision about coverage (drives the
        # "Locum Coverage" block and the "Coverage needed" warning).
        regular_out = [s['physician'] for s in staff_today
                       if s['is_out'] and not s['no_coverage']]
        clinic_data.append({
            'clinic': clinic,
            'assignments': assignments,
            'staff_today': staff_today,
            'regular_out': regular_out,
            # One link per out physician (NROC or PSA), straight to the
            # assignment page for their time-off request.
            'out_links': [
                {'physician': p, 'req_pk': out_reqs[p.id]}
                for p in regular_out if p.id not in covered_today_ids
            ],
        })

    available_locums = Physician.objects.filter(
        is_active=True, physician_type='locum'
    ).exclude(
        coverage_assignments__date=view_date
    )

    # Off today but not on any clinic's schedule for this day (e.g. an admin
    # day): no clinic card would mention them, yet the calendar lists them
    # as off — so list them here too.
    off_elsewhere = list(Physician.objects.filter(
        pk__in=out_ids - listed_ids, is_active=True,
        physician_type__in=['regular', 'psa'],
    ).order_by('last_name', 'first_name'))

    return render(request, 'coverage_tracker/clinic_list.html', {
        'clinic_data': clinic_data,
        'off_elsewhere': off_elsewhere,
        'view_date': view_date,
        'available_locums': available_locums,
        'reassignments': reassignments,
        'reassignable_physicians': Physician.objects.filter(
            is_active=True, physician_type__in=['regular', 'psa']
        ).order_by('last_name', 'first_name'),
        'all_clinics': clinics,
        'session_choices': DayReassignment.SESSION_CHOICES,
    })

@admin_required
def reassign_physician_day(request):
    """Manually reassign an NROC/PSA physician to a different clinic for one
    day (or one half day), straight from the clinics page."""
    if request.method != 'POST':
        return redirect('clinic_list')

    date_str = request.POST.get('date', '')
    try:
        target_date = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        messages.error(request, 'Invalid date.')
        return redirect('clinic_list')

    back = f'/clinics/?date={target_date}'
    try:
        physician = Physician.objects.get(
            pk=request.POST.get('physician'), is_active=True,
            physician_type__in=['regular', 'psa'])
        clinic = Clinic.objects.get(pk=request.POST.get('clinic'), is_active=True)
    except (Physician.DoesNotExist, Clinic.DoesNotExist, ValueError, TypeError):
        messages.error(request, 'Pick a physician and a clinic.')
        return redirect(back)

    session = request.POST.get('session', 'full')
    if session not in dict(DayReassignment.SESSION_CHOICES):
        session = 'full'

    reassignment = DayReassignment(
        physician=physician, clinic=clinic, date=target_date,
        session=session, note=request.POST.get('note', '').strip(),
    )
    try:
        reassignment.full_clean()
        reassignment.save()
    except ValidationError as e:
        messages.error(request, ' '.join(
            m for msgs in e.message_dict.values() for m in msgs))
        return redirect(back)

    messages.success(
        request,
        f'{physician} reassigned to {clinic} on {target_date} '
        f'({reassignment.get_session_display()}).')
    return redirect(back)


@admin_required
def delete_reassignment(request, pk):
    if request.method != 'POST':
        return redirect('clinic_list')
    reassignment = get_object_or_404(DayReassignment, pk=pk)
    back = f'/clinics/?date={reassignment.date}'
    messages.success(
        request,
        f'Removed reassignment: {reassignment.physician} → '
        f'{reassignment.clinic} on {reassignment.date}.')
    reassignment.delete()
    return redirect(back)


@login_required_custom
def calendar_view(request):
    """Monthly calendar: who is scheduled at which clinic each day, and who
    is off. Clicking a day shows the full per-clinic summary for that day.

    Uses the same layering as the clinics page: weekly schedule -> legacy
    clinic affiliation fallback -> one-day reassignments, plus approved
    time off for the 'off' list.

    Optional ?physician=<pk> filter: the grid then shows, in each day cell,
    where and when that one physician is working (clinic + AM/PM/Full day),
    whether they are off, and — for locums — who they are covering. The day
    panel is narrowed to the same physician.
    """
    today = date.today()
    year = _int_param(request, 'year', today.year)
    month = _int_param(request, 'month', today.month)

    # Physician filter (any active physician; unknown ids are ignored)
    selected = None
    sel_raw = request.GET.get('physician', '')
    if sel_raw.isdigit():
        selected = Physician.objects.filter(pk=int(sel_raw), is_active=True).first()
    filter_groups = []
    active = list(Physician.objects.filter(is_active=True).order_by(
        'last_name', 'first_name'))
    for label, ptype in (('NROC', 'regular'), ('PSA', 'psa'), ('Locums', 'locum')):
        members = [p for p in active if p.physician_type == ptype]
        if members:
            filter_groups.append({'label': label, 'physicians': members})
    if not (1 <= month <= 12):
        month = today.month
    if not (2000 <= year <= 2100):
        year = today.year

    first_of_month = date(year, month, 1)
    prev_month = (first_of_month - timedelta(days=1)).replace(day=1)
    next_month = (first_of_month + timedelta(days=32)).replace(day=1)

    # Calendar grid (weeks start on Sunday), including adjacent-month days.
    cal = calendar.Calendar(firstweekday=6)
    weeks = cal.monthdatescalendar(year, month)
    span_start, span_end = weeks[0][0], weeks[-1][-1]

    # ── Bulk-fetch everything for the whole grid ──────────────────────────
    clinics = list(Clinic.objects.filter(is_active=True))

    schedule_rows = list(ClinicSchedule.objects.filter(
        physician__is_active=True).select_related('physician', 'clinic'))
    schedule_managed_ids = {r.physician_id for r in schedule_rows}
    slots_by_weekday = {}
    for r in schedule_rows:
        slots_by_weekday.setdefault(r.day_of_week, []).append(r)

    legacy_pairs = []  # (physician, clinic) for physicians without a weekly grid
    for c in Clinic.objects.filter(is_active=True).prefetch_related('regular_physicians'):
        for p in c.regular_physicians.all():
            if p.is_active and p.id not in schedule_managed_ids:
                legacy_pairs.append((p, c))

    reassigns_by_date = {}
    for r in DayReassignment.objects.filter(
            date__gte=span_start, date__lte=span_end,
            physician__is_active=True).select_related('physician', 'clinic'):
        reassigns_by_date.setdefault(r.date, []).append(r)

    off_by_date = {}
    for req in TimeOffRequest.objects.filter(
            status='approved', start_date__lte=span_end, end_date__gte=span_start,
            physician__is_active=True,
            physician__physician_type__in=['regular', 'psa'],
            ).select_related('physician').prefetch_related('days'):
        # Per-day approval aware: only individually approved days show as "off"
        for d in req.approved_workdays():
            if span_start <= d <= span_end:
                off_by_date.setdefault(d, set()).add(req.physician)

    # Locum coverage: date -> {covered_physician_id: covering locum}
    cover_by_date = {}
    for ca in CoverageAssignment.objects.filter(
            date__gte=span_start, date__lte=span_end,
            covering_physician__isnull=False,
            covered_physician__isnull=False,
            ).select_related('covering_physician', 'covered_physician'):
        cover_by_date.setdefault(ca.date, {})[ca.covered_physician_id] = ca.covering_physician

    # Shifts the selected physician is covering as a locum: date -> [assignment]
    sel_covering = {}
    if selected is not None:
        for ca in CoverageAssignment.objects.filter(
                covering_physician=selected, no_coverage_needed=False,
                date__gte=span_start, date__lte=span_end,
                ).select_related('clinic', 'covered_physician').order_by('date'):
            sel_covering.setdefault(ca.date, []).append(ca)
    sel_days_working = sel_days_off = 0

    holidays, extra, holiday_names = set(), set(), {}
    for y in {span_start.year, span_end.year}:
        holiday_names.update(get_holiday_names(y))
        extra |= get_extra_workdays(y)
    holidays = set(holiday_names)

    # ── Per-day staffing (same layering as the clinics page) ──────────────
    def staffing_for(day):
        effective = {}   # physician -> {'am': set(clinic_ids), 'pm': ...}
        reassigned_slots = set()

        def sess_for(p):
            return effective.setdefault(p, {'am': set(), 'pm': set()})

        for slot in slots_by_weekday.get(day.weekday(), []):
            sess_for(slot.physician)[slot.session].add(slot.clinic_id)
        for p, c in legacy_pairs:
            s = sess_for(p)
            s['am'].add(c.id)
            s['pm'].add(c.id)
        for r in reassigns_by_date.get(day, []):
            s = sess_for(r.physician)
            for ss in (['am', 'pm'] if r.session == 'full' else [r.session]):
                s[ss] = {r.clinic_id}
                reassigned_slots.add((r.physician.id, ss, r.clinic_id))

        by_clinic = {}   # clinic_id -> {physician: set(sessions)}
        for p, s in effective.items():
            for ss in ('am', 'pm'):
                for cid in s[ss]:
                    by_clinic.setdefault(cid, {}).setdefault(p, set()).add(ss)
        return by_clinic, reassigned_slots

    weeks_data = []
    day_summaries = {}   # date iso -> JSON-safe summary for the click panel
    for week in weeks:
        row = []
        for day in week:
            workday = is_workday(day, holidays, extra)
            cell = {
                'date': day,
                'in_month': day.month == month,
                'is_workday': workday,
                'holiday': holiday_names.get(day),
                'is_today': day == today,
                'clinics': [],
                'off': [],
            }
            summary = {
                'label': f"{day.strftime('%A, %B')} {day.day}, {day.year}",
                'workday': workday,
                'clinics': [],
                'off': [],
            }
            if workday:
                by_clinic, reassigned_slots = staffing_for(day)
                off_today = off_by_date.get(day, set())
                covers = cover_by_date.get(day, {})
                for c in clinics:
                    people = by_clinic.get(c.id)
                    if not people:
                        continue
                    staff = []
                    for p, sessions in sorted(
                            people.items(),
                            key=lambda kv: (kv[0].last_name, kv[0].first_name)):
                        staff.append({
                            'id': p.id,
                            'name': str(p),
                            'initials': f"{p.first_name[:1]}{p.last_name[:1]}".upper(),
                            'label': ('Full day' if sessions >= {'am', 'pm'}
                                      else ('AM' if 'am' in sessions else 'PM')),
                            'out': p in off_today,
                            'covered_by': (str(covers[p.id])
                                           if p in off_today and p.id in covers
                                           else None),
                            'psa': p.is_psa,
                            'reassigned': any(
                                (p.id, ss, c.id) in reassigned_slots
                                for ss in sessions),
                        })
                    cell['clinics'].append({'clinic': c, 'staff': staff})
                    summary['clinics'].append(
                        {'name': c.name, 'staff': staff})
                off_sorted = sorted(
                    off_today, key=lambda p: (p.last_name, p.first_name))
                cell['off'] = off_sorted
                summary['off'] = [str(p) for p in off_sorted]
                summary['off_detail'] = [
                    {'name': str(p), 'psa': p.is_psa,
                     'covered_by': str(covers[p.id]) if p.id in covers else None}
                    for p in off_sorted]

            # ── Physician filter: this one physician's day ────────────────
            if selected is not None:
                mine = []
                for c in summary['clinics']:
                    for st in c['staff']:
                        if st['id'] == selected.id:
                            mine.append({
                                'clinic': c['name'], 'label': st['label'],
                                'out': st['out'], 'reassigned': st['reassigned'],
                                'covering': None,
                            })
                covering = []
                for ca in sel_covering.get(day, []):
                    covered = str(ca.covered_physician) if ca.covered_physician else None
                    hours = f'{ca.hours.normalize():f} hrs' if ca.hours else ''
                    covering.append({'clinic': ca.clinic.name, 'hours': hours,
                                     'for': covered})
                    mine.append({
                        'clinic': ca.clinic.name, 'label': hours,
                        'out': False, 'reassigned': False,
                        'covering': covered or 'clinic coverage',
                    })
                is_off = any(p.id == selected.id for p in cell['off'])
                cell['mine'] = mine
                cell['mine_off'] = is_off
                cell['mine_covered_by'] = next(
                    (o['covered_by'] for o in summary.get('off_detail', [])
                     if o['name'] == str(selected) and is_off), None)
                # Narrow the click panel to the selected physician
                summary['clinics'] = [
                    {'name': c['name'],
                     'staff': [st for st in c['staff'] if st['id'] == selected.id]}
                    for c in summary['clinics']
                    if any(st['id'] == selected.id for st in c['staff'])]
                summary['off_detail'] = [
                    o for o in summary.get('off_detail', [])
                    if is_off and o['name'] == str(selected)]
                summary['off'] = [o['name'] for o in summary['off_detail']]
                summary['covering'] = covering
                cell['off'] = [p for p in cell['off'] if p.id == selected.id]
                if day.month == month:
                    if is_off:
                        sel_days_off += 1
                    elif any(not m['out'] for m in mine):
                        sel_days_working += 1
            day_summaries[day.isoformat()] = summary
            row.append(cell)
        weeks_data.append(row)

    return render(request, 'coverage_tracker/calendar.html', {
        'weeks': weeks_data,
        'month_label': f"{calendar.month_name[month]} {year}",
        'prev_month': prev_month,
        'next_month': next_month,
        'today': today,
        'day_summaries': day_summaries,
        'weekday_headers': ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'],
        'filter_groups': filter_groups,
        'selected_physician': selected,
        'sel_days_working': sel_days_working,
        'sel_days_off': sel_days_off,
        'view_year': year,
        'view_month': month,
    })


@admin_required
def assign_day_coverage(request):
    """Assign a locum to cover one physician for a single day, straight from
    the clinics page. Works for both NROC and PSA physicians (records are
    created directly, like the time-off assignment flow)."""
    if request.method != 'POST':
        return redirect('clinic_list')

    date_str = request.POST.get('date', '')
    try:
        target_date = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        messages.error(request, 'Invalid date.')
        return redirect('clinic_list')

    back = f'/clinics/?date={target_date}'

    try:
        clinic = Clinic.objects.get(pk=request.POST.get('clinic'), is_active=True)
        physician = Physician.objects.get(
            pk=request.POST.get('physician'), is_active=True,
            physician_type__in=['regular', 'psa'])
        locum = Physician.objects.get(
            pk=request.POST.get('locum'), is_active=True, physician_type='locum')
    except (Clinic.DoesNotExist, Physician.DoesNotExist, ValueError, TypeError):
        messages.error(request, 'Could not assign coverage — invalid selection.')
        return redirect(back)

    try:
        hours = Decimal(request.POST.get('hours', '').strip() or '8.00')
        if hours < 0:
            hours = Decimal('8.00')
    except InvalidOperation:
        hours = Decimal('8.00')

    try:
        with transaction.atomic():
            existing = CoverageAssignment.objects.filter(
                covered_physician=physician, date=target_date).first()
            if existing:
                existing.covering_physician = locum
                existing.clinic = clinic
                existing.hours = hours
                existing.no_coverage_needed = False
                existing.no_coverage_reason = ''
                existing.save()
                saved_assignment = existing
            else:
                saved_assignment = CoverageAssignment.objects.create(
                    clinic=clinic,
                    covering_physician=locum,
                    covered_physician=physician,
                    date=target_date,
                    hours=hours,
                    notes=f'Single-day assignment from clinics page ({target_date})',
                )
    except IntegrityError:
        messages.error(
            request,
            f'{locum} already has an assignment at {clinic.name} on '
            f'{target_date:%b %d}. Pick a different locum.')
        return redirect(back)

    _notify_locum_assigned(
        [saved_assignment],
        assigned_by=request.user.get_full_name() or request.user.username,
        covered_physician=physician,
    )
    messages.success(
        request,
        f'{locum} assigned to cover {physician} at {clinic.name} on '
        f'{target_date:%b %d, %Y}.')
    return redirect(back)


@admin_required
def add_clinic(request):
    if request.method == 'POST':
        form = ClinicForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Clinic added.')
            return redirect('clinic_list')
    else:
        form = ClinicForm()
    return render(request, 'coverage_tracker/form_page.html', {
        'form': form, 'title': 'Add Clinic', 'back_url': 'clinic_list'
    })


@admin_required
def edit_clinic(request, pk):
    clinic = get_object_or_404(Clinic, pk=pk)
    if request.method == 'POST':
        form = ClinicForm(request.POST, instance=clinic)
        if form.is_valid():
            form.save()
            messages.success(request, 'Clinic updated.')
            return redirect('clinic_list')
    else:
        form = ClinicForm(instance=clinic)
    return render(request, 'coverage_tracker/form_page.html', {
        'form': form, 'title': f'Edit {clinic}', 'back_url': 'clinic_list'
    })


@admin_required
def add_coverage(request):
    if request.method == 'POST':
        form = CoverageAssignmentForm(request.POST)
        if form.is_valid():
            assigned_by = request.user.get_full_name() or request.user.username
            if form.is_repeat:
                # Routine weekly coverage (e.g. a locum working this clinic
                # every Mon/Wed): one row per matching workday. Days that
                # already have this locum at this clinic are left alone.
                template = form.save(commit=False)
                dates = form.repeat_dates()
                existing = set(CoverageAssignment.objects.filter(
                    clinic=template.clinic,
                    covering_physician=template.covering_physician,
                    date__in=dates,
                ).values_list('date', flat=True))
                created = []
                with transaction.atomic():
                    for d in dates:
                        if d in existing:
                            continue
                        created.append(CoverageAssignment.objects.create(
                            clinic=template.clinic,
                            covering_physician=template.covering_physician,
                            covered_physician=template.covered_physician,
                            date=d,
                            hours=template.hours,
                            hourly_rate_override=template.hourly_rate_override,
                            notes=template.notes,
                        ))
                if created:
                    _notify_locum_assigned(created, assigned_by=assigned_by,
                                           covered_physician=template.covered_physician)
                    msg = (f'{len(created)} coverage day(s) added for '
                           f'{template.covering_physician} at {template.clinic.name} '
                           f'({created[0].date:%b %d} – {created[-1].date:%b %d, %Y}).')
                    if form.is_open_ended:
                        msg += (' Open-ended: days are scheduled two years ahead — submit '
                                'again later to extend, or use "End routine" on the '
                                'Clinics page to stop.')
                    if existing:
                        msg += f' {len(existing)} day(s) already assigned were skipped.'
                    messages.success(request, msg)
                    return redirect(f'/clinics/?date={created[0].date}')
                messages.info(request, 'No new coverage days: every matching day was '
                                       'already assigned or fell on a holiday.')
                return redirect('clinic_list')

            assignment = form.save()
            _notify_locum_assigned(
                [assignment],
                assigned_by=assigned_by,
                covered_physician=assignment.covered_physician,
            )
            messages.success(request, 'Coverage assignment added.')
            return redirect('clinic_list')
    else:
        date_str = request.GET.get('date', str(date.today()))
        form = CoverageAssignmentForm(initial={'date': date_str})
    return render(request, 'coverage_tracker/form_page.html', {
        'form': form, 'title': 'Assign Locum Coverage', 'back_url': 'clinic_list'
    })


@admin_required
def delete_coverage(request, pk):
    assignment = get_object_or_404(CoverageAssignment, pk=pk)
    date_str = str(assignment.date)
    if request.method != 'POST':
        return redirect(f'/clinics/?date={date_str}')
    assignment.delete()
    messages.success(request, 'Coverage assignment removed.')
    return redirect(f'/clinics/?date={date_str}')


@admin_required
def end_routine_coverage(request):
    """End a locum's recurring (routine) coverage at a clinic.

    Removes every coverage row for this locum at this clinic on or after the
    given date that is NOT tied to a specific covered physician — i.e. the
    rows created by the weekly-repeat option on Assign Locum Coverage.
    Earlier days are kept for cost history; days where the locum covers a
    named physician's time off are left alone.
    """
    if request.method != 'POST':
        return redirect('clinic_list')
    date_str = request.POST.get('date', '')
    try:
        from_date = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        messages.error(request, 'Invalid date.')
        return redirect('clinic_list')
    back = f'/clinics/?date={from_date}'
    try:
        locum = Physician.objects.get(pk=request.POST.get('locum'), physician_type='locum')
        clinic = Clinic.objects.get(pk=request.POST.get('clinic'))
    except (Physician.DoesNotExist, Clinic.DoesNotExist, ValueError, TypeError):
        messages.error(request, 'Invalid locum or clinic.')
        return redirect(back)

    qs = CoverageAssignment.objects.filter(
        clinic=clinic, covering_physician=locum, date__gte=from_date,
        covered_physician__isnull=True, no_coverage_needed=False,
    )
    last = qs.order_by('-date').values_list('date', flat=True).first()
    n, _ = qs.delete()
    if n:
        messages.success(
            request,
            f'Ended routine coverage: removed {n} day(s) for {locum} at {clinic.name} '
            f'from {from_date:%b %d} through {last:%b %d, %Y}.')
    else:
        messages.info(request, f'No routine coverage days for {locum} at {clinic.name} '
                               f'on or after {from_date:%b %d, %Y}.')
    return redirect(back)


@locum_contacts_access_required
def locum_contacts(request):
    """Contact sheet for locum physicians: name, phone, email, and free-text
    notes. Phone, email, and notes are editable inline (one save per locum).

    Admins can edit; PSA physician administrators get a read-only view.
    """
    locums = Physician.objects.filter(
        is_active=True, physician_type='locum'
    ).order_by('last_name', 'first_name')
    can_edit = request.user.profile.is_admin

    if request.method == 'POST':
        if not can_edit:
            messages.error(request, 'Only administrators can edit locum contact information.')
            return redirect('locum_contacts')
        locum = get_object_or_404(
            Physician, pk=request.POST.get('locum_pk'), physician_type='locum'
        )
        phone = request.POST.get('phone', '').strip()
        email = request.POST.get('email', '').strip()
        notes = request.POST.get('contact_notes', '').strip()

        if not email:
            messages.error(request, f'Email is required for {locum}.')
            return redirect('locum_contacts')

        # email is unique across physicians - guard against collisions
        if Physician.objects.exclude(pk=locum.pk).filter(email__iexact=email).exists():
            messages.error(
                request,
                f'Could not save {locum}: the email "{email}" is already used by another physician.'
            )
            return redirect('locum_contacts')

        locum.phone = phone
        locum.email = email
        locum.contact_notes = notes
        try:
            locum.full_clean(exclude=None, validate_unique=False)
        except ValidationError as e:
            field_errors = '; '.join(
                f"{field}: {', '.join(errs)}" for field, errs in e.message_dict.items()
            )
            messages.error(request, f'Could not save {locum}: {field_errors}')
            return redirect('locum_contacts')
        locum.save()
        messages.success(request, f'Contact info updated for {locum}.')
        return redirect('locum_contacts')

    return render(request, 'coverage_tracker/locum_contacts.html', {
        'locums': locums,
        'can_edit': can_edit,
    })


@locum_contacts_access_required
def locum_reports(request):
    """Monthly timesheet-style report for one locum: date, hours, facility,
    and supervising (covered) physician per shift, mirroring the Northside
    physician time sheet. Each shift defaults to 8 hours unless the coverage
    record has explicit hours.

    Open to admins and PSA physician administrators (same rule as the Locum
    Contacts page). The page is read-only: it only runs and prints reports.
    """
    today = date.today()
    locums = Physician.objects.filter(
        is_active=True, physician_type='locum'
    ).order_by('last_name', 'first_name')

    # Selected locum (default: first) and month ('YYYY-MM', default: current).
    locum = None
    locum_pk = request.GET.get('locum')
    if locum_pk:
        locum = locums.filter(pk=locum_pk).first()
    if locum is None:
        locum = locums.first()

    month_str = request.GET.get('month', '')
    try:
        report_year, report_month = (int(x) for x in month_str.split('-'))
        date(report_year, report_month, 1)  # validates
    except (ValueError, TypeError):
        report_year, report_month = today.year, today.month

    rows, total_hours = [], Decimal('0')
    if locum:
        assignments = CoverageAssignment.objects.filter(
            covering_physician=locum, no_coverage_needed=False,
            date__year=report_year, date__month=report_month,
        ).select_related('clinic', 'covered_physician').order_by('date')
        for a in assignments:
            hours = a.hours if a.hours else Decimal('8')
            total_hours += hours
            rows.append({
                'date': a.date,
                'hours': hours,
                'facility': a.clinic.name,
                'supervisor': str(a.covered_physician) if a.covered_physician else '—',
            })

    # Pad with blank rows so the printed sheet looks like the paper form.
    blank_rows = range(max(0, 15 - len(rows)))

    return render(request, 'coverage_tracker/locum_reports.html', {
        'locums': locums,
        'locum': locum,
        'rows': rows,
        'blank_rows': blank_rows,
        'total_hours': total_hours,
        'month_value': f'{report_year}-{report_month:02d}',
        'month_label': f'{calendar.month_name[report_month]}, {report_year}',
        'facilities': sorted({r['facility'] for r in rows}),
    })


@admin_required
def locum_costs(request):
    
    # Locum costs run on the locum fiscal year: Oct 1 - Sep 30, labeled by the
    # year it ends (FY2026 = Oct 1 2025 - Sep 30 2026). Totals reset every 10/1.
    year = _int_param(request, 'year', current_locum_fiscal_year())
    month = _int_param(request, 'month', 0)  # 0 = no month filter
    fy_start, fy_end = locum_fiscal_year_range(year)

    assignments = CoverageAssignment.objects.filter(
        date__gte=fy_start, date__lte=fy_end, no_coverage_needed=False
    ).select_related('covering_physician', 'clinic', 'covered_physician')

    if month:
        assignments = assignments.filter(date__month=month)

    assignments = assignments.order_by('date', 'clinic')
    #for a in list(assignments):
        #print(a)
        #a.delete()

    # Per-locum rollup
    locums = Physician.objects.filter(is_active=True, physician_type='locum')
    locum_data = []
    grand_total = Decimal('0.00')
    grand_hours = Decimal('0.00')

    for p in locums:
        yr_assignments = [a for a in assignments if a.covering_physician_id == p.id]
        hours = sum(((a.hours or Decimal('0.00')) for a in yr_assignments), Decimal('0.00'))
        cost = sum(a.cost for a in yr_assignments)
        grand_total += cost
        grand_hours += hours
        
        locum_data.append({
            'physician': p,
            'hours': hours,
            'cost': cost,
            'standard_rate': p.hourly_rate,
        })

    # Monthly breakdown
    # Monthly breakdown (fiscal year order: Oct ... Sep)
    monthly_totals = {}
    for a in CoverageAssignment.objects.filter(
        date__gte=fy_start, date__lte=fy_end
    ).select_related('covering_physician'):
        if a.no_coverage_needed or a.covering_physician is None:          # ← guard
            continue
        m = a.date.month
        if m not in monthly_totals:
            monthly_totals[m] = {'hours': 0, 'cost': Decimal('0.00')}
        monthly_totals[m]['hours'] += (a.hours or Decimal('0.00'))
        monthly_totals[m]['cost'] += a.cost

    months = []
    month_names = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']
    fiscal_month_order = [10, 11, 12, 1, 2, 3, 4, 5, 6, 7, 8, 9]
    for i in fiscal_month_order:
        d = monthly_totals.get(i, {'hours': Decimal('0.00'), 'cost': Decimal('0.00')})
        months.append({'num': i, 'name': month_names[i-1], **d})
    #num_assigned = 0
    num_assigned = sum(1 for s in locum_data if s['hours'] > 0)
    #print([1 for s in locum_data if s['days'] > 0])
    if grand_hours > 0:
        avg_hourly_rate = (grand_total / grand_hours).quantize(Decimal('0.01'))
    else:
        avg_hourly_rate = Decimal('0.00')
    


    context = {
        'year': year,
        'month_filter': month,
        'assignments': assignments,
        'locum_data': locum_data,
        'months': months,
        'grand_total': grand_total,
        'grand_hours': grand_hours,
        'avg_hourly_rate': avg_hourly_rate,
        'assigned_count': num_assigned,
        'years': [2023, 2024, 2025, 2026, 2027],
    }
    return render(request, 'coverage_tracker/locum_costs.html', context)


@can_approve_required
def availability_view(request):
    selected_date = request.GET.get('date', str(date.today()))
    try:
        view_date = datetime.datetime.strptime(selected_date, '%Y-%m-%d').date()
    except ValueError:
        view_date = date.today()

    week_start = view_date - timedelta(days=view_date.weekday())
    all_days = [week_start + timedelta(days=i) for i in range(21)]

    holidays = set(get_holidays(week_start.year))
    if all_days[-1].year != week_start.year:
        holidays |= set(get_holidays(all_days[-1].year))

    extra = get_extra_workdays(week_start.year)
    if all_days[-1].year != week_start.year:
        extra |= get_extra_workdays(all_days[-1].year)
   

    calendar_days = [d for d in all_days if is_workday(d, holidays, extra) or (d in holidays and d.weekday() < 5)]


    # All active physicians (not just locums)
    all_physicians = Physician.objects.filter(is_active=True, physician_type = 'locum').order_by('last_name', 'first_name')

    time_off = TimeOffRequest.objects.filter(
        status='approved',
        start_date__lte=calendar_days[-1],
        end_date__gte=calendar_days[0]
    ).prefetch_related('days')

    off_set = set()
    for req in time_off:
        # Per-day approval aware: only individually approved days count as off
        for d in req.approved_workdays():
            off_set.add((req.physician_id, d))

    assigned_set = set()
    for a in CoverageAssignment.objects.filter(
        date__gte=calendar_days[0], date__lte=calendar_days[-1]
    ):
        assigned_set.add((a.covering_physician_id, a.date))

    # Load manual availability overrides for all physicians
    avail_map = {}
    for av in PhysicianAvailability.objects.filter(
        date__gte=calendar_days[0], date__lte=calendar_days[-1]
    ):
        avail_map[(av.physician_id, av.date)] = 'available' if av.is_available else 'unavailable'

    grid = []
    for p in all_physicians:
        row = []
        for d in calendar_days:
            if d in holidays:
                row.append('holiday')
            elif (p.id, d) in assigned_set:
                row.append('assigned')
            elif (p.id, d) in off_set:
                row.append('unavailable')
            elif (p.id, d) in avail_map:
                row.append(avail_map[(p.id, d)])
            else:
                row.append('available')
        grid.append({'physician': p, 'days': row})

    return render(request, 'coverage_tracker/availability.html', {
        'grid': grid,
        'calendar_days': calendar_days,
        'view_date': view_date,
        'today': date.today(),
        'holiday_set': holidays,
        'is_admin': bool(getattr(getattr(request.user, 'profile', None), 'is_admin', False)),
    })


@can_approve_required
def update_availability_note(request):
    """AJAX endpoint: save a free-text availability note for a physician."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required.'}, status=405)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

    try:
        physician = Physician.objects.get(pk=data.get('physician_id'), is_active=True)
    except (Physician.DoesNotExist, ValueError, TypeError):
        return JsonResponse({'error': 'Physician not found.'}, status=404)

    note = (data.get('note') or '').strip()
    if len(note) > 500:
        return JsonResponse({'error': 'Note is too long (500 characters max).'}, status=400)

    physician.availability_notes = note
    physician.save(update_fields=['availability_notes'])
    return JsonResponse({'ok': True, 'note': note})


@can_approve_required
def update_availability(request):
    """AJAX endpoint: set a physician's availability for a specific date."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required.'}, status=405)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

    status = data.get('status')  # 'available', 'assigned', 'unavailable'
    if status == 'assigned':
        # Cannot assign via this endpoint; return error
        return JsonResponse({'error': 'Use the coverage assignment form to assign coverage.'}, status=400)
    if status not in ('available', 'unavailable'):
        return JsonResponse({'error': 'Invalid status.'}, status=400)

    try:
        physician = Physician.objects.get(pk=data.get('physician_id'), is_active=True)
    except (Physician.DoesNotExist, ValueError, TypeError):
        return JsonResponse({'error': 'Physician not found.'}, status=404)

    try:
        target_date = datetime.datetime.strptime(data.get('date') or '', '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'error': 'Invalid date.'}, status=400)

    removed = CoverageAssignment.objects.filter(
        covering_physician=physician,
        date=target_date,
    ).delete()[0]

    PhysicianAvailability.objects.update_or_create(
        physician=physician,
        date=target_date,
        defaults={'is_available': (status == 'available')},
    )

    return JsonResponse({
        'ok': True,
        'status': status,
        'assignments_removed': removed,
    })


@can_approve_required
def approved_time_off_coverage(request):
    """
    Shows all approved time-off requests with per-day locum coverage.
    """
    today = date.today()
    year = _int_param(request, 'year', today.year)

    approved_requests = TimeOffRequest.objects.filter(
        status='approved',
        start_date__year=year,
    ).select_related('physician').order_by('-start_date')

    enriched = []
    for req in approved_requests:
        existing_coverage = {
            a.date: a
            for a in CoverageAssignment.objects.filter(
                covered_physician=req.physician,
                date__gte=req.start_date,
                date__lte=req.end_date,
            ).select_related('covering_physician', 'clinic')
        }

        # Only individually-approved days need coverage
        all_dates = req.approved_workdays()

        day_coverage = []
        uncovered_dates = []
        for day in all_dates:
            assignment = existing_coverage.get(day)
            day_coverage.append({'date': day, 'assignment': assignment})
            if not assignment:
                uncovered_dates.append(day)

        has_full_coverage = len(uncovered_dates) == 0
        has_partial_coverage = bool(existing_coverage) and not has_full_coverage

        enriched.append({
            'request': req,
            'day_coverage': day_coverage,
            'coverage': list(existing_coverage.values()),
            'uncovered_dates': uncovered_dates,
            'has_full_coverage': has_full_coverage,
            'has_partial_coverage': has_partial_coverage,
            'duration': req.duration_days,
        })

    years = list(range(today.year - 1, today.year + 3))

    return render(request, 'coverage_tracker/approved_time_off_coverage.html', {
        'enriched': enriched,
        'year': year,
        'years': years,
        'today': today,
    })


def _build_day_locum_data(all_locums, day, current_covered_physician=None):
    """Helper: for a given date, return each locum with conflict info.

    A "conflict" means the locum is already covering someone ELSE on this day.
    The locum who's already assigned to `current_covered_physician` is NOT a
    conflict — they are the currently-selected assignment and must stay in
    the dropdown so the template can mark them as selected.
    """
    result = []
    for locum in all_locums:
        # Find any assignments for this locum on this day
        conflicting_qs = CoverageAssignment.objects.filter(
            covering_physician=locum, date=day
        ).exclude(covered_physician=None)

        # Ignore the assignment that covers the physician we're editing right now
        if current_covered_physician is not None:
            conflicting_qs = conflicting_qs.exclude(covered_physician=current_covered_physician)

        conflict = conflicting_qs.exists()

        # Always include the locum — show the conflict tag if they're
        # genuinely double-booked on some OTHER physician's coverage.
        result.append({
            'physician': locum,
            'has_conflict': conflict,
        })
    return result


@can_approve_required
def assign_locum_to_time_off(request, pk):
    """
    Per-day locum assignment for a time-off request.
    Shows each uncovered day with its own locum + clinic selector.
    """
    req = get_object_or_404(TimeOffRequest, pk=pk, status='approved')

    # Build the date list: approved days only (per-day approval aware;
    # falls back to every business day for legacy requests without day rows)
    all_dates = req.approved_workdays() or req.workdays()

    # Existing assignments keyed by date
    existing_assignments = {
        a.date: a
        for a in CoverageAssignment.objects.filter(
            covered_physician=req.physician,
            date__gte=req.start_date,
            date__lte=req.end_date,
        ).select_related('covering_physician', 'clinic')
    }

    if request.method == 'POST':
        clinics = {c.pk: c for c in Clinic.objects.filter(is_active=True)}
        locums = {p.pk: p for p in Physician.objects.filter(is_active=True, physician_type='locum')}
        saved = 0
        errors = []
        locum_assignments = []  # rows saved this submit, for the notification email

        for day in all_dates:
            date_key = day.strftime('%Y-%m-%d')
            mode = request.POST.get(f'mode_{date_key}', 'locum')    
            locum_id = request.POST.get(f'locum_{date_key}')
            clinic_id = request.POST.get(f'clinic_{date_key}')
            clear = request.POST.get(f'clear_{date_key}')
            hours_raw = request.POST.get(f'hours_{date_key}', '').strip()
            no_cov_reason = request.POST.get(                              # ← NEW
                f'no_coverage_reason_{date_key}', ''
            ).strip()

            existing = existing_assignments.get(day)

            if clear:
                if existing:
                    existing.delete()
                continue


            if mode == 'none':
                if not no_cov_reason:
                    errors.append(
                        f'{day.strftime("%b %d")}: A reason is required when marking '
                        f'a day as "no coverage needed".'
                    )
                    continue
                if not clinic_id:
                    errors.append(
                        f'{day.strftime("%b %d")}: A clinic must still be assigned '
                        f'to the day off, even when no coverage is needed.'
                    )
                    continue
                try:
                    clinic_id_int = int(clinic_id)
                except (ValueError, TypeError):
                    continue
                clinic = clinics.get(clinic_id_int)
                if not clinic:
                    continue

                if existing:
                    existing.no_coverage_needed = True
                    existing.no_coverage_reason = no_cov_reason
                    existing.covering_physician = None
                    existing.clinic = clinic
                    existing.hours = None
                    existing.hourly_rate_override = None
                    existing.save()
                else:
                    CoverageAssignment.objects.create(
                        clinic=clinic,
                        covering_physician=None,
                        covered_physician=req.physician,
                        date=day,
                        hours=None,
                        no_coverage_needed=True,
                        no_coverage_reason=no_cov_reason,
                        notes=f'No coverage needed for time off: {req.start_date} – {req.end_date}',
                    )
                saved += 1
                continue

            



            if locum_id and not clinic_id:
                errors.append(f'{day.strftime("%b %d")}: A locum is selected but no clinic is assigned.')
                continue
            if clinic_id and not locum_id:
                errors.append(f'{day.strftime("%b %d")}: A clinic is selected but no locum is assigned.')
                continue
            if not locum_id and not clinic_id:
                continue  # Both blank — intentionally skipped

            
            try:
                locum_id = int(locum_id)
                clinic_id = int(clinic_id)
            except (ValueError, TypeError):
                continue

            try:
                hours_value = Decimal(hours_raw) if hours_raw else Decimal('8.00')
                if hours_value < 0:
                    hours_value = Decimal('8.00')
            except (InvalidOperation, TypeError):
                hours_value = Decimal('8.00')


            locum = locums.get(locum_id)
            clinic = clinics.get(clinic_id)
            if not locum or not clinic:
                continue

            if existing:
                # Update existing assignment
                existing.covering_physician = locum
                existing.clinic = clinic
                existing.hours = hours_value
                existing.no_coverage_needed = False                     # ← NEW
                existing.no_coverage_reason = ''
                existing.save()
                saved += 1
                locum_assignments.append(existing)
            else:
                created = CoverageAssignment.objects.create(
                    clinic=clinic,
                    covering_physician=locum,
                    covered_physician=req.physician,
                    date=day,
                    hours=hours_value,
                    notes=f'Assigned for time off: {req.start_date} – {req.end_date}',
                )
                saved += 1
                locum_assignments.append(created)

        # Notify the main email list about any locum days saved this submit
        _notify_locum_assigned(
            locum_assignments,
            assigned_by=request.user.get_full_name() or request.user.username,
            covered_physician=req.physician,
        )
        if errors:
            for err in errors:
                messages.error(request, err)
            # ... rebuild day_rows ...
            return redirect('assign_locum_to_time_off', pk=req.pk)


        messages.success(request, f'Coverage updated: {saved} day(s) saved for {req.physician}.')
        return redirect('approved_time_off_coverage')

    # GET — build per-day rows
    all_locums = Physician.objects.filter(is_active=True, physician_type='locum')
    clinics = Clinic.objects.filter(is_active=True)
    physician_clinics = list(req.physician.assigned_clinics.filter(is_active=True))
    default_clinic = physician_clinics[0] if physician_clinics else None



    

    day_rows = []
    for day in all_dates:
        existing = existing_assignments.get(day)
        locum_options = _build_day_locum_data(all_locums, day,current_covered_physician=req.physician)
        day_rows.append({
            'date': day,
            'existing': existing,
            'locum_options': locum_options,
            'is_covered': existing is not None,
        })

    return render(request, 'coverage_tracker/assign_locum.html', {
        'req': req,
        'day_rows': day_rows,
        'clinics': clinics,
        'physician_clinics': physician_clinics,
        'default_clinic': default_clinic,
        'all_dates': all_dates,
    })


@can_approve_required
def edit_coverage_for_time_off(request, pk):
    """
    Edit existing per-day coverage for an approved time-off request.
    Same form as assign but pre-populated with existing assignments.
    """
    # Reuse the same view — just redirect to assign page
    return redirect('assign_locum_to_time_off', pk=pk)


@can_approve_required
def delete_time_off_coverage_day(request, assignment_pk):
    """Delete a single day's coverage assignment, redirect back to coverage page."""
    if request.method != 'POST':
        return redirect('approved_time_off_coverage')
    assignment = get_object_or_404(CoverageAssignment, pk=assignment_pk)
    covered = assignment.covered_physician
    assignment.delete()
    if covered:
        messages.success(request, f'Coverage removed for {covered} on {assignment.date}.')
    else:
        messages.success(request, 'Coverage assignment removed.')
    return redirect('approved_time_off_coverage')


@can_approve_required
def mark_availability(request):
    if request.method == 'POST':
        form = PhysicianAvailabilityForm(request.POST)
        if form.is_valid():
            PhysicianAvailability.objects.update_or_create(
                physician=form.cleaned_data['physician'],
                date=form.cleaned_data['date'],
                defaults={
                    'is_available': form.cleaned_data['is_available'],
                    'notes': form.cleaned_data.get('notes', '')
                }
            )
            messages.success(request, 'Availability updated.')
            return redirect('availability')
    else:
        form = PhysicianAvailabilityForm()
    return render(request, 'coverage_tracker/form_page.html', {
        'form': form, 'title': 'Mark Locum Availability', 'back_url': 'availability'
    })


@login_required_custom
def psa_coverage_request_view(request):
    year = _int_param(request, 'year', date.today().year)
    physicians = Physician.objects.filter(is_active=True, physician_type='psa').order_by('last_name', 'first_name')
    data = []
    for p in physicians:
        # Days where a locum actually covered this PSA physician
        assignments = CoverageAssignment.objects.filter(
            covered_physician=p, date__year=year, no_coverage_needed=False,
        ).select_related('covering_physician', 'clinic').order_by('date')



        total_hours = sum(((a.hours or Decimal('0.00')) for a in assignments), Decimal('0.00'))
        total_cost = sum((a.cost for a in assignments), Decimal('0.00'))

        data.append({
            'physician': p,
            'assignments': assignments,
            'total': len(assignments),
            'total_hours': total_hours,
            'total_cost': total_cost,
        })
    # Sort: physicians with the most locum-covered days first
    data.sort(key=lambda r: r['total'], reverse=True)

    return render(request, 'coverage_tracker/psa_coverage_requests.html', {
        'data': data,
        'year': year,
    })


@login_required_custom
def add_coverage_request(request):
    from django import forms as dj_forms

    profile = getattr(request.user, 'profile', None)

    # Only logins whose scope covers PSA physicians (or admins) may record
    # PSA coverage requests.
    if 'psa' not in _scope_types(profile):
        messages.error(request, 'You do not have permission to record PSA coverage requests.')
        return redirect('time_off_list')

    # Only approvers (admins / physician administrators) may set a status;
    # everyone else's submissions are always recorded as 'pending'.
    can_set_status = bool(profile and profile.can_approve_time_off)

    class CoverageRequestForm(dj_forms.Form):
        physician = dj_forms.ModelChoiceField(
            queryset=Physician.objects.filter(is_active=True, physician_type='psa'),
            label='PSA Physician'
        )
        requested_date = dj_forms.DateField(widget=dj_forms.DateInput(attrs={'type': 'date'}))
        status = dj_forms.ChoiceField(choices=CoverageRequest.STATUS_CHOICES, initial='pending')
        notes = dj_forms.CharField(required=False, widget=dj_forms.Textarea(attrs={'rows': 2}))

    if request.method == 'POST':
        form = CoverageRequestForm(request.POST)
        if not can_set_status:
            form.fields.pop('status', None)
        if form.is_valid():
            status = form.cleaned_data['status'] if can_set_status else 'pending'
            CoverageRequest.objects.update_or_create(
                physician=form.cleaned_data['physician'],
                requested_date=form.cleaned_data['requested_date'],
                defaults={
                    'status': status,
                    'notes': form.cleaned_data.get('notes', ''),
                }
            )
            messages.success(request, 'Coverage request recorded.')
            return redirect('psa_coverage_request')
    else:
        form = CoverageRequestForm()
        if not can_set_status:
            form.fields.pop('status', None)
    return render(request, 'coverage_tracker/form_page.html', {
        'form': form,
        'title': 'Add PSA Coverage Request',
        'back_url': 'psa_coverage_request',
    })


@login_required_custom
def delete_coverage_request(request, pk):
    req = get_object_or_404(CoverageRequest, pk=pk)
    if request.method != 'POST':
        return redirect('psa_coverage_request')
    profile = getattr(request.user, 'profile', None)
    if not (profile and profile.can_approve_time_off and 'psa' in _scope_types(profile)):
        messages.error(request, 'You do not have permission to delete coverage requests.')
        return redirect('psa_coverage_request')
    req.delete()
    messages.success(request, 'Coverage request deleted.')
    return redirect('psa_coverage_request')


# ─── Auth Views ──────────────────────────────────────────────────────────────

def _post_login_landing(user):
    """Where to send a user after login (or when they hit '/').
    Admins get the dashboard; everyone else goes to the time-off list.
    """
    profile = getattr(user, 'profile', None)
    if profile and profile.is_admin:
        return 'dashboard'
    
    if profile and profile.is_nursing:
        return 'clinic_list'

    return 'time_off_list'

def login_view(request):
    if request.user.is_authenticated:
        return redirect(_post_login_landing(request.user))
    form = AuthenticationForm(request, data=request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user = form.get_user()
        login(request, user)
        # Ensure profile exists
        UserProfile.objects.get_or_create(user=user)
        next_url = request.GET.get('next') or request.POST.get('next')
        # Honor "next" only if it's set and not the root/dashboard
        # (otherwise non-admins would still get bounced to a forbidden page)
        if next_url and next_url not in ('/', '/dashboard/', '/dashboard'):
            return redirect(next_url)
        return redirect(_post_login_landing(user))
    return render(request, 'coverage_tracker/login.html', {'form': form, 'next': request.GET.get('next', '')})


def logout_view(request):
    logout(request)
    return redirect('/login/')


# ─── User Management (Admin only) ────────────────────────────────────────────

@admin_required
def user_management(request):
    from django.contrib.auth.models import User as DjangoUser
    users = DjangoUser.objects.select_related('profile').order_by('last_name', 'first_name')
    # Ensure profile exists for all users
    for u in users:
        UserProfile.objects.get_or_create(user=u)
    users = DjangoUser.objects.select_related('profile__physician').order_by('last_name', 'first_name')
    return render(request, 'coverage_tracker/user_management.html', {'users': users})


@admin_required
def add_user(request):
    from django.contrib.auth.models import User as DjangoUser
    from django import forms as dj_forms

    class AddUserForm(dj_forms.Form):
        
        username     = dj_forms.CharField(max_length=150, widget=dj_forms.TextInput(attrs={'class': 'form-control'}))
        password     = dj_forms.CharField(widget=dj_forms.PasswordInput(attrs={'class': 'form-control'}), min_length=6)
        role         = dj_forms.ChoiceField(choices=[('physician', 'Physician'),('physician_admin', 'Physician Administrator'), ('admin', 'Administrator'), ('nursing', 'Clinical')],
                                             widget=dj_forms.Select(attrs={'class': 'form-control'}))
        
        scope        = dj_forms.ChoiceField(
            label='Group',
            choices=[
                ('nroc', 'NROC Physicians'),
                ('psa', 'PSA Physicians'),
                ('all', 'Both NROC and PSA'),
            ],
            initial='nroc',
            widget=dj_forms.Select(attrs={'class': 'form-control'}),
        )

        

    if request.method == 'POST':
        form = AddUserForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            if DjangoUser.objects.filter(username=cd['username']).exists():
                form.add_error('username', 'Username already taken.')
            else:
                user = DjangoUser.objects.create_user(
                    username=cd['username'],
                    
                    password=cd['password'],
                    
                )
                UserProfile.objects.update_or_create(
                user=user,
                defaults={
                    'role': form.cleaned_data['role'],
                    'scope': form.cleaned_data.get('scope', 'nroc'),
                    'physician': None,
                },
            )
                messages.success(request, f"Account created for {user.get_full_name() or user.username}.")
                return redirect('user_management')
    else:
        form = AddUserForm()

    return render(request, 'coverage_tracker/form_page.html', {
        'form': form,
        'title': 'Add User Account',
        'back_url': 'user_management',
    })


@admin_required
def edit_user(request, pk):
    from django.contrib.auth.models import User as DjangoUser
    from django import forms as dj_forms

    user = get_object_or_404(DjangoUser, pk=pk)
    profile, _ = UserProfile.objects.get_or_create(user=user)

    class EditUserForm(dj_forms.Form):
        
       
        role        = dj_forms.ChoiceField(choices=[('physician', 'Physician'), ('physician_admin', 'Physician Administrator'), ('admin', 'Administrator'), ('nursing', 'Clinical')],
                                            widget=dj_forms.Select(attrs={'class': 'form-control'}))
        scope   = dj_forms.ChoiceField(
            label='Group',
            choices=[
                ('nroc', 'NROC Physicians'),
                ('psa', 'PSA Physicians'),
                ('all', 'Both NROC and PSA'),
            ],
            initial='nroc',
            widget=dj_forms.Select(attrs={'class': 'form-control'}),
        )
       
        new_password = dj_forms.CharField(
            required=False, min_length=6,
            widget=dj_forms.PasswordInput(attrs={'class': 'form-control', 'placeholder': 'Leave blank to keep current'}),
            help_text='Only fill this in to change the password.'
        )
        is_active   = dj_forms.BooleanField(required=False, initial=True)

    if request.method == 'POST':
        form = EditUserForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            
            user.is_active  = cd.get('is_active', True)
            if cd.get('new_password'):
                user.set_password(cd['new_password'])
            user.save()
            profile.role      = cd['role']
            profile.scope     = cd.get('scope', 'nroc')
            profile.physician = None
            profile.save()
            messages.success(request, f"Account updated for {user.get_full_name() or user.username}.")
            return redirect('user_management')
    else:
        form = EditUserForm(initial={
            'first_name': user.first_name,
            'last_name':  user.last_name,
            'email':      user.email,
            'role':       profile.role,
            'scope':      profile.scope,
            
            'is_active':  user.is_active,
        })

    return render(request, 'coverage_tracker/form_page.html', {
        'form': form,
        'title': f'Edit Account — {user.get_full_name() or user.username}',
        'back_url': 'user_management',
    })


@admin_required
def delete_user(request, pk):
    from django.contrib.auth.models import User as DjangoUser
    user = get_object_or_404(DjangoUser, pk=pk)
    if request.method != 'POST':
        # Never delete on GET (link prefetchers, typed URLs, etc.)
        return redirect('user_management')
    if user == request.user:
        messages.error(request, "You cannot delete your own account.")
        return redirect('user_management')
    name = user.get_full_name() or user.username
    user.delete()
    messages.success(request, f"Account for {name} deleted.")
    return redirect('user_management')


# ─── Change Password (all logged-in users) ───────────────────────────────────

@admin_required  
def change_password(request):
    from django import forms as dj_forms
    from django.contrib.auth import update_session_auth_hash

    class ChangePasswordForm(dj_forms.Form):
        current_password = dj_forms.CharField(
            widget=dj_forms.PasswordInput(attrs={'class': 'form-control'}),
            label='Current Password'
        )
        new_password = dj_forms.CharField(
            widget=dj_forms.PasswordInput(attrs={'class': 'form-control'}),
            label='New Password', min_length=6
        )
        confirm_password = dj_forms.CharField(
            widget=dj_forms.PasswordInput(attrs={'class': 'form-control'}),
            label='Confirm New Password'
        )

        def clean(self):
            cleaned = super().clean()
            if cleaned.get('new_password') != cleaned.get('confirm_password'):
                raise dj_forms.ValidationError('New passwords do not match.')
            return cleaned

    if request.method == 'POST':
        form = ChangePasswordForm(request.POST)
        if form.is_valid():
            if not request.user.check_password(form.cleaned_data['current_password']):
                form.add_error('current_password', 'Current password is incorrect.')
            else:
                request.user.set_password(form.cleaned_data['new_password'])
                request.user.save()
                update_session_auth_hash(request, request.user)
                messages.success(request, 'Password updated successfully.')
                return redirect('dashboard')
    else:
        form = ChangePasswordForm()

    return render(request, 'coverage_tracker/form_page.html', {
        'form': form,
        'title': 'Change Password',
        'back_url': 'dashboard',
    })

# ─── On-Call Schedule Views ─────────────────────────────────────────────────
#
# On-call is weekend-only: each entry covers Saturday + Sunday as a single
# assignment, keyed by the Saturday date.
#
# Viewing is open to every authenticated user.
# Create / edit / delete is admin-only.

def _weekend_starts_in_range(start_date, end_date):
    monday = start_date - timedelta(days=start_date.weekday())
    while monday <= end_date:
        yield monday
        monday += timedelta(days=7)


@login_required_custom
def on_call_schedule(request):
    """Display the week on-call schedule.

    Query params:
      - group:      'nroc' | 'psa' | 'all'   (default 'all')
      - start_date: ISO date (default today)
      - end_date:   ISO date (default start_date + 90 days, ~13 weekends)

    Every authenticated user can view this page.
    """
    group_filter = request.GET.get('group', 'all')
    if group_filter not in ('nroc', 'psa', 'all'):
        group_filter = 'all'

    today = date.today()

    try:
        start_date = datetime.datetime.strptime(
            request.GET.get('start_date', ''), '%Y-%m-%d'
        ).date()
    except (ValueError, TypeError):
        start_date = today
    try:
        end_date = datetime.datetime.strptime(
            request.GET.get('end_date', ''), '%Y-%m-%d'
        ).date()
    except (ValueError, TypeError):
        end_date = start_date + timedelta(days=90)

    if end_date < start_date:
        end_date = start_date + timedelta(days=90)

    # Pull every entry whose Saturday is inside the requested window
    entries_qs = OnCallSchedule.objects.filter(
        weekend_start_date__gte=start_date - timedelta(days=6),
        weekend_start_date__lte=end_date,
    ).select_related('physician').order_by('weekend_start_date', 'group')

    if group_filter in ('nroc', 'psa'):
        entries_qs = entries_qs.filter(group=group_filter)

    by_weekend = {}
    for mon in _weekend_starts_in_range(start_date, end_date):
        by_weekend[mon] = {
            'monday': mon,
            'sunday': mon + timedelta(days=6),
            'nroc': [],
            'psa': [],
        }

    for entry in entries_qs:
        mon = entry.weekend_start_date
        if mon in by_weekend:
            by_weekend[mon][entry.group].append(entry)

    weekend_rows = [by_weekend[m] for m in sorted(by_weekend.keys())]

    current_shift_monday = today - timedelta(days=today.weekday())

    

    is_admin = getattr(getattr(request.user, 'profile', None), 'is_admin', False)

    return render(request, 'coverage_tracker/on_call_schedule.html', {
        'weekend_rows': weekend_rows,
        'group_filter': group_filter,
        'start_date': start_date,
        'end_date': end_date,
        'today': today,
        'current_shift_monday': current_shift_monday,
        'is_admin': is_admin,
        'show_nroc': group_filter in ('nroc', 'all'),
        'show_psa': group_filter in ('psa', 'all'),
    })


# AFTER
@admin_required
def add_on_call(request):
    """Admin: add a new week on-call entry."""
    initial_group = request.GET.get('group')  # 'nroc' / 'psa' optional preselect
    initial_weekend = request.GET.get('weekend_start_date')  # 'YYYY-MM-DD' optional

    if request.method == 'POST':
        form = OnCallScheduleForm(request.POST)
        if form.is_valid():
            entry = form.save(commit=False)
            try:
                entry.save()
                messages.success(
                    request,
                    f"Week on-call added: {entry.physician} — {entry.weekend_label}."
                )
                return redirect('on_call_schedule')
            except IntegrityError:
                # Race: another admin saved a conflicting row between our
                # form.is_valid() check and this save. Surface the same
                # friendly message we'd have shown if we'd caught it earlier.
                form.add_error(
                    None,
                    "Another admin just saved a conflicting entry. "
                    "Please reload the schedule and try again."
                )
        # Falls through to re-render with form errors visible
    else:
        form = OnCallScheduleForm(group=initial_group, weekend_start_date=initial_weekend)

    return render(request, 'coverage_tracker/on_call_form.html', {
        'form': form,
        'title': 'Add Week On-Call',
        'back_url': 'on_call_schedule',
    })


@admin_required
def edit_on_call(request, pk):
    """Admin: edit an existing week on-call entry."""
    entry = get_object_or_404(OnCallSchedule, pk=pk)

    if request.method == 'POST':
        form = OnCallScheduleForm(request.POST, instance=entry)
        if form.is_valid():
            updated = form.save(commit=False)
            try:
                updated.save()
                messages.success(request, 'Week on-call updated.')
                return redirect('on_call_schedule')
            except IntegrityError:
                form.add_error(
                    None,
                    "Another admin just saved a conflicting entry. "
                    "Please reload the schedule and try again."
                )
    else:
        form = OnCallScheduleForm(instance=entry)

    return render(request, 'coverage_tracker/on_call_form.html', {
        'form': form,
        'title': 'Edit Week On-Call',
        'back_url': 'on_call_schedule',
        'entry': entry,
    })

@admin_required
def delete_on_call(request, pk):
    """Admin: delete an on-call entry."""
    entry = get_object_or_404(OnCallSchedule, pk=pk)
    if request.method == 'POST':
        entry.delete()
        messages.success(request, 'Week on-call removed.')
        return redirect('on_call_schedule')
    return render(request, 'coverage_tracker/on_call_confirm_delete.html', {
        'entry': entry,
    })


# ─── Work Days (Admin only) ────────────────────────────────────────────
# Turn a Saturday or Sunday into a work day (rare: e.g. the Sunday before
# Christmas) so time off is tracked per day and locum coverage can be
# assigned and costed for it. See models.ExtraWorkday.

def _parse_iso_date(value):
    try:
        return datetime.datetime.strptime((value or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


def _time_off_spanning(day):
    """Non-cancelled time-off requests whose date range includes `day`."""
    return (TimeOffRequest.objects
            .filter(start_date__lte=day, end_date__gte=day)
            .exclude(status='cancelled')
            .select_related('physician')
            .prefetch_related('days')
            .order_by('physician__last_name', 'physician__first_name', 'start_date'))


def _work_day_add_effects(day):
    """What adding `day` as a work day does to each existing request."""
    effects = []
    for req in _time_off_spanning(day):
        # Same rule as TimeOffRequest.ensure_day_rows(): the new day inherits
        # an approved/denied request's status, otherwise it starts pending.
        status = req.status if req.status in ('approved', 'denied') else 'pending'
        effects.append({'req': req, 'status': status})
    return effects


def _work_day_remove_effects(day):
    """What removing `day` does to each existing request."""
    effects = []
    for req in _time_off_spanning(day):
        rows = list(req.days.all())
        if rows:
            row = next((d for d in rows if d.date == day), None)
            if row is None:
                continue
            status = row.status
            days_left = len(rows) - 1
        else:
            status = req.status  # legacy request without per-day rows
            days_left = len(req.workdays()) - 1
        effects.append({'req': req, 'status': status, 'days_left': days_left})
    return effects


def _resync_time_off_for(day):
    """Bring per-day rows in line after `day` became / stopped being a work
    day. Legacy requests (no day rows) compute their days on the fly and need
    nothing. Returns the number of requests whose rows were re-synced."""
    count = 0
    for req in _time_off_spanning(day):
        if not list(req.days.all()):
            continue
        req.ensure_day_rows()
        req.sync_status_from_days()
        count += 1
    return count


def _work_days_context(**extra):
    today = date.today()
    manual = list(ExtraWorkday.objects.select_related('created_by'))
    automatic = sorted(
        d for y in (today.year, today.year + 1)
        for d in get_auto_extra_workdays(y) if d >= today)
    manual_h = list(ExtraHoliday.objects.select_related('created_by'))
    auto_names = {}
    for y in (today.year, today.year + 1):
        names = get_holiday_names(y)
        auto_names.update({d: names[d] for d in get_auto_holidays(y)})
    horizon = today + timedelta(days=366)
    ctx = {
        'upcoming': [w for w in manual if w.date >= today],
        'past': sorted((w for w in manual if w.date < today),
                       key=lambda w: w.date, reverse=True),
        'automatic': automatic,
        'holidays_upcoming': [h for h in manual_h if h.date >= today],
        'holidays_past': sorted((h for h in manual_h if h.date < today),
                                key=lambda h: h.date, reverse=True),
        'holidays_automatic': [
            {'date': d, 'name': n} for d, n in sorted(auto_names.items())
            if today <= d <= horizon],
        'today': today,
    }
    ctx.update(extra)
    return ctx


@admin_required
def work_days(request):
    return render(request, 'coverage_tracker/work_days.html', _work_days_context())


@admin_required
def add_work_day(request):
    if request.method != 'POST':
        return redirect('work_days')

    day = _parse_iso_date(request.POST.get('date'))
    note = (request.POST.get('note') or '').strip()[:200]
    if day is None:
        messages.error(request, 'Pick a date.')
        return redirect('work_days')

    work_day = ExtraWorkday(date=day, note=note, created_by=request.user)
    try:
        work_day.full_clean()
    except ValidationError as e:
        if ExtraWorkday.objects.filter(date=day).exists():
            messages.error(request, f'{day:%A, %b %d, %Y} is already a work day.')
        else:
            messages.error(request, ' '.join(
                m for msgs in e.message_dict.values() for m in msgs))
        return redirect('work_days')

    if request.POST.get('confirm') != '1':
        # Step 1: show what will change, nothing saved yet.
        return render(request, 'coverage_tracker/work_days.html', _work_days_context(
            preview_add={'date': day, 'note': note,
                         'effects': _work_day_add_effects(day)}))

    with transaction.atomic():
        work_day.save()
        synced = _resync_time_off_for(day)
    msg = f'{day:%A, %b %d, %Y} is now a work day.'
    if synced:
        msg += (f' {synced} existing time-off request'
                f'{"s now include" if synced != 1 else " now includes"} that day.')
    messages.success(request, msg)
    return redirect('work_days')


@admin_required
def remove_work_day(request, pk):
    work_day = get_object_or_404(ExtraWorkday, pk=pk)
    if request.method != 'POST':
        return redirect('work_days')
    day = work_day.date

    if request.POST.get('confirm') != '1':
        assignments = (CoverageAssignment.objects.filter(date=day)
                       .select_related('covering_physician', 'covered_physician', 'clinic')
                       .order_by('clinic__name'))
        return render(request, 'coverage_tracker/work_days.html', _work_days_context(
            preview_remove={'work_day': work_day,
                            'effects': _work_day_remove_effects(day),
                            'assignments': assignments}))

    with transaction.atomic():
        work_day.delete()
        synced = _resync_time_off_for(day)
    kept = CoverageAssignment.objects.filter(date=day).count()
    msg = f'{day:%A, %b %d, %Y} is no longer a work day.'
    if synced:
        msg += (f' That day was taken off {synced} time-off request'
                f'{"s" if synced != 1 else ""}.')
    if kept:
        msg += (f' {kept} coverage assignment{"s" if kept != 1 else ""} on that '
                f'date {"were" if kept != 1 else "was"} kept (remove on the Clinics '
                'page if the day was not worked).')
    messages.success(request, msg)
    return redirect('work_days')


# ─── Holidays added by hand (Admin only) ───────────────────────────────
# Turn a work day into a holiday (rare: e.g. Christmas Eve). The date then
# behaves like a built-in holiday: not a time-off day (not charged), greyed
# out on the calendar, skipped by repeating locum coverage. See
# models.ExtraHoliday. Lives on the same Work Days page.

def _coverage_on(day):
    return (CoverageAssignment.objects.filter(date=day)
            .select_related('covering_physician', 'covered_physician', 'clinic')
            .order_by('clinic__name'))


@admin_required
def add_holiday(request):
    if request.method != 'POST':
        return redirect('work_days')

    day = _parse_iso_date(request.POST.get('date'))
    name = (request.POST.get('name') or '').strip()[:100]
    if day is None:
        messages.error(request, 'Pick a date.')
        return redirect('work_days')

    holiday = ExtraHoliday(date=day, name=name, created_by=request.user)
    try:
        holiday.full_clean()
    except ValidationError as e:
        if ExtraHoliday.objects.filter(date=day).exists():
            messages.error(request, f'{day:%A, %b %d, %Y} is already a holiday.')
        else:
            messages.error(request, ' '.join(
                m for msgs in e.message_dict.values() for m in msgs))
        return redirect('work_days')

    if request.POST.get('confirm') != '1':
        # Step 1: show what will change, nothing saved yet.
        return render(request, 'coverage_tracker/work_days.html', _work_days_context(
            preview_add_holiday={'date': day, 'name': name,
                                 'effects': _work_day_remove_effects(day),
                                 'assignments': _coverage_on(day)}))

    remove_coverage = request.POST.get('remove_coverage') == '1'
    with transaction.atomic():
        holiday.save()
        synced = _resync_time_off_for(day)
        removed = 0
        if remove_coverage:
            removed = CoverageAssignment.objects.filter(date=day).count()
            CoverageAssignment.objects.filter(date=day).delete()
    kept = CoverageAssignment.objects.filter(date=day).count()
    msg = f'{day:%A, %b %d, %Y} is now a holiday.'
    if synced:
        msg += (f' That day was taken off {synced} time-off request'
                f'{"s" if synced != 1 else ""} (no longer charged).')
    if removed:
        msg += f' {removed} coverage assignment{"s" if removed != 1 else ""} removed.'
    if kept:
        msg += (f' {kept} coverage assignment{"s" if kept != 1 else ""} on that date '
                f'{"were" if kept != 1 else "was"} kept and still '
                f'count{"" if kept != 1 else "s"} toward locum pay.')
    messages.success(request, msg)
    return redirect('work_days')


@admin_required
def remove_holiday(request, pk):
    holiday = get_object_or_404(ExtraHoliday, pk=pk)
    if request.method != 'POST':
        return redirect('work_days')
    day = holiday.date

    if request.POST.get('confirm') != '1':
        return render(request, 'coverage_tracker/work_days.html', _work_days_context(
            preview_remove_holiday={'holiday': holiday,
                                    'effects': _work_day_add_effects(day)}))

    with transaction.atomic():
        holiday.delete()
        synced = _resync_time_off_for(day)
    msg = f'{day:%A, %b %d, %Y} is a normal work day again.'
    if synced:
        msg += (f' {synced} existing time-off request'
                f'{"s now include" if synced != 1 else " now includes"} that day.')
    messages.success(request, msg)
    return redirect('work_days')
