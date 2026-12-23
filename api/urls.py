from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .calendar_feed import calendar_feed_ics, calendar_feed_link
from .private_media import private_media
from .views import (
    DogViewSet, PhotoViewSet, UserProfileViewSet, DateChangeRequestViewSet,
    GroupMediaViewSet, CommentViewSet, BoardingRequestViewSet, DeviceTokenViewSet,
    DailyDogAssignmentViewSet, SupportQueryViewSet, ContactInquiryViewSet,
    ClosureDayViewSet, DogNoteViewSet, DogChangeLogViewSet, StaffAvailabilityViewSet, DayOffRequestViewSet,
    DogProfileChangeRequestViewSet, VaccinationRecordViewSet, VaccinationCertificateViewSet,
    WaitlistEntryViewSet, DogAddressViewSet,
    VehicleViewSet, VehicleDefectViewSet, FacilityDefectViewSet, IntakeRequestViewSet, DogLinkRequestViewSet,
    InvoiceViewSet, IncidentViewSet,
    StaffHRRecordViewSet, StaffPayRateViewSet, StaffMeetingViewSet,
    StaffAppraisalViewSet, SicknessAbsenceViewSet, StaffTrainingRecordViewSet,
    StaffCertificationViewSet,
    ComplianceCheckTypeViewSet, ComplianceCheckLogViewSet,
    request_password_reset, verify_otp, reset_password, change_password, change_email,
    delete_account, postcode_lookup, daycare_settings, submit_contact_inquiry,
    xero_status, xero_connect, xero_callback, xero_disconnect,
    billing_settings, customer_rates,
    xero_contact_matches, xero_pin_contact, xero_contact_search,
    roadworks_for_date, street_manager_webhook,
)

router = DefaultRouter()
router.register(r'profile', UserProfileViewSet, basename='profile')
router.register(r'dogs', DogViewSet, basename='dog')
router.register(r'photos', PhotoViewSet, basename='photo')
router.register(r'date-change-requests', DateChangeRequestViewSet, basename='date-change-request')
router.register(r'feed', GroupMediaViewSet, basename='feed')
router.register(r'comments', CommentViewSet, basename='comment')
router.register(r'boarding-requests', BoardingRequestViewSet, basename='boarding-requests')
router.register(r'device-tokens', DeviceTokenViewSet, basename='device-tokens')
router.register(r'daily-assignments', DailyDogAssignmentViewSet, basename='daily-assignments')
router.register(r'support-queries', SupportQueryViewSet, basename='support-queries')
router.register(r'closure-days', ClosureDayViewSet, basename='closure-days')
router.register(r'dog-notes', DogNoteViewSet, basename='dog-notes')
router.register(r'dog-change-logs', DogChangeLogViewSet, basename='dog-change-logs')
router.register(r'staff-availability', StaffAvailabilityViewSet, basename='staff-availability')
router.register(r'day-off-requests', DayOffRequestViewSet, basename='day-off-requests')
router.register(r'contact-inquiries', ContactInquiryViewSet, basename='contact-inquiries')
router.register(r'dog-profile-changes', DogProfileChangeRequestViewSet, basename='dog-profile-changes')
router.register(r'vaccinations', VaccinationRecordViewSet, basename='vaccinations')
router.register(r'vaccination-certificates', VaccinationCertificateViewSet, basename='vaccination-certificates')
router.register(r'waitlist', WaitlistEntryViewSet, basename='waitlist')
router.register(r'vehicles', VehicleViewSet, basename='vehicles')
router.register(r'vehicle-defects', VehicleDefectViewSet, basename='vehicle-defects')
router.register(r'facility-defects', FacilityDefectViewSet, basename='facility-defects')
router.register(r'intake-requests', IntakeRequestViewSet, basename='intake-requests')
router.register(r'dog-link-requests', DogLinkRequestViewSet, basename='dog-link-requests')
router.register(r'invoices', InvoiceViewSet, basename='invoices')
router.register(r'incidents', IncidentViewSet, basename='incidents')
router.register(r'staff-hr', StaffHRRecordViewSet, basename='staff-hr')
router.register(r'staff-pay-rates', StaffPayRateViewSet, basename='staff-pay-rates')
router.register(r'staff-meetings', StaffMeetingViewSet, basename='staff-meetings')
router.register(r'staff-appraisals', StaffAppraisalViewSet, basename='staff-appraisals')
router.register(r'staff-absences', SicknessAbsenceViewSet, basename='staff-absences')
router.register(r'staff-training', StaffTrainingRecordViewSet, basename='staff-training')
router.register(r'staff-certifications', StaffCertificationViewSet, basename='staff-certifications')
router.register(r'compliance-checks', ComplianceCheckTypeViewSet, basename='compliance-checks')
router.register(r'compliance-logs', ComplianceCheckLogViewSet, basename='compliance-logs')
router.register(r'dog-addresses', DogAddressViewSet, basename='dog-addresses')

urlpatterns = [
    path('', include(router.urls)),
    path('calendar-feed/', calendar_feed_link, name='calendar-feed'),
    # Public by necessity: calendar apps can't log in. The token is the
    # credential — see api/calendar_feed.py.
    path('calendar-feed/<str:token>.ics', calendar_feed_ics, name='calendar-feed-ics'),
    # No login by necessity: image and video widgets send none. The signed,
    # expiring token is the credential — see api/private_media.py.
    path('private-media/<str:token>/<str:filename>', private_media, name='private-media'),
    path('daycare-settings/', daycare_settings, name='daycare-settings'),
    path('billing-settings/', billing_settings, name='billing-settings'),
    path('customer-rates/', customer_rates, name='customer-rates'),
    path('xero/status/', xero_status, name='xero-status'),
    path('xero/connect/', xero_connect, name='xero-connect'),
    path('xero/callback/', xero_callback, name='xero-callback'),
    path('xero/disconnect/', xero_disconnect, name='xero-disconnect'),
    path('xero/contact-matches/', xero_contact_matches, name='xero-contact-matches'),
    path('xero/pin-contact/', xero_pin_contact, name='xero-pin-contact'),
    path('xero/contacts/', xero_contact_search, name='xero-contact-search'),
    path('password/reset/request/', request_password_reset, name='password-reset-request'),
    path('password/reset/verify/', verify_otp, name='password-reset-verify'),
    path('password/reset/confirm/', reset_password, name='password-reset-confirm'),
    path('password/change/', change_password, name='password-change'),
    path('account/email/', change_email, name='account-email'),
    path('account/delete/', delete_account, name='account-delete'),
    path('postcode/lookup/', postcode_lookup, name='postcode-lookup'),
    path('roadworks/', roadworks_for_date, name='roadworks'),
    # Public by necessity: AWS SNS posts here. Trust comes from the message
    # signature, not from authentication — see api/sns.py.
    path('roadworks/street-manager-webhook/', street_manager_webhook, name='street-manager-webhook'),
    # Outside the contact-inquiries/ router prefix so the DefaultRouter detail
    # route can't shadow it.
    path('public/contact-inquiry/', submit_contact_inquiry, name='public-contact-inquiry'),
]
