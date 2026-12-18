from django.urls import path
from . import views

urlpatterns = [
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('', views.dashboard, name='dashboard'),

    # Physicians
    path('physicians/', views.physician_list, name='physician_list'),
    path('physicians/add/', views.add_physician, name='add_physician'),
    path('physicians/<int:pk>/', views.physician_detail, name='physician_detail'),
    path('physicians/<int:pk>/edit/', views.edit_physician, name='edit_physician'),
    path('physicians/<int:pk>/schedule/', views.physician_schedule, name='physician_schedule'),
    path('physicians/<int:pk>/delete/', views.delete_physician, name='delete_physician'),
    path('physicians/psa/coverage-requests/', views.psa_coverage_request_view, name='psa_coverage_request'),
    path('physicians/psa/coverage-requests/add/', views.add_coverage_request, name='add_coverage_request'),
    path('physicians/psa/coverage-requests/<int:pk>/delete/', views.delete_coverage_request, name='delete_coverage_request'),

    # Time Off
    path('time-off/', views.time_off_list, name='time_off_list'),
    path('time-off/add/', views.add_time_off, name='add_time_off'),
    path('time-off/approved-coverage/', views.approved_time_off_coverage, name='approved_time_off_coverage'),
    path('time-off/<int:pk>/edit/', views.edit_time_off, name='edit_time_off'),
    path('time-off/<int:pk>/approve/', views.approve_time_off, name='approve_time_off'),
    path('time-off/<int:pk>/deny/', views.deny_time_off, name='deny_time_off'),
    path('time-off/<int:pk>/cancel/', views.cancel_time_off, name='cancel_time_off'),
    path('time-off/<int:pk>/assign-locum/', views.assign_locum_to_time_off, name='assign_locum_to_time_off'),
    # Per-day approval + popup locum assignment
    path('time-off/day/<int:pk>/approve/', views.approve_time_off_day, name='approve_time_off_day'),
    path('time-off/day/<int:pk>/deny/', views.deny_time_off_day, name='deny_time_off_day'),
    path('time-off/<int:pk>/assign-locums/', views.assign_locums_group, name='assign_locums_group'),
    path('coverage-day/<int:assignment_pk>/delete/', views.delete_time_off_coverage_day, name='delete_time_off_coverage_day'),

    # Calendar
    path('calendar/', views.calendar_view, name='calendar'),

    # Extra work days (admin only): turn a Saturday/Sunday into a work day
    path('work-days/', views.work_days, name='work_days'),
    path('work-days/add/', views.add_work_day, name='add_work_day'),
    path('work-days/<int:pk>/remove/', views.remove_work_day, name='remove_work_day'),
    # Holidays added by hand (admin only): turn a work day into a holiday
    path('work-days/holidays/add/', views.add_holiday, name='add_holiday'),
    path('work-days/holidays/<int:pk>/remove/', views.remove_holiday, name='remove_holiday'),

    # Clinics & Coverage
    path('clinics/', views.clinic_list, name='clinic_list'),
    path('clinics/assign-day/', views.assign_day_coverage, name='assign_day_coverage'),
    path('clinics/reassign/', views.reassign_physician_day, name='reassign_physician_day'),
    path('clinics/reassign/<int:pk>/delete/', views.delete_reassignment, name='delete_reassignment'),
    path('clinics/add/', views.add_clinic, name='add_clinic'),
    path('clinics/<int:pk>/edit/', views.edit_clinic, name='edit_clinic'),
    path('coverage/add/', views.add_coverage, name='add_coverage'),
    path('coverage/<int:pk>/delete/', views.delete_coverage, name='delete_coverage'),
    path('coverage/end-routine/', views.end_routine_coverage, name='end_routine_coverage'),
    path('locum-costs/', views.locum_costs, name='locum_costs'),
    path('locum-reports/', views.locum_reports, name='locum_reports'),
    path('locum-contacts/', views.locum_contacts, name='locum_contacts'),

    # Availability
    path('availability/', views.availability_view, name='availability'),
    path('availability/mark/', views.mark_availability, name='mark_availability'),
    path('availability/update/', views.update_availability, name='update_availability'),
    path('availability/note/', views.update_availability_note, name='update_availability_note'),

    # User Management (admin only)
    path('users/', views.user_management, name='user_management'),
    path('users/add/', views.add_user, name='add_user'),
    path('users/<int:pk>/edit/', views.edit_user, name='edit_user'),
    path('users/<int:pk>/delete/', views.delete_user, name='delete_user'),

    # Account
    path('account/password/', views.change_password, name='change_password'),

    # On-Call Schedule
    # Viewing: open to all authenticated users (any physician role).
    # Add/edit/delete: admin only (enforced in the views).
    path('on-call/', views.on_call_schedule, name='on_call_schedule'),
    path('on-call/add/', views.add_on_call, name='add_on_call'),
    path('on-call/<int:pk>/edit/', views.edit_on_call, name='edit_on_call'),
    path('on-call/<int:pk>/delete/', views.delete_on_call, name='delete_on_call'),
]
