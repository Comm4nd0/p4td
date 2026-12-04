import 'dart:async';

import 'package:flutter/material.dart';
import 'package:picons/picons.dart';
import 'package:cached_network_image/cached_network_image.dart';
import 'package:package_info_plus/package_info_plus.dart';
import 'package:upgrader/upgrader.dart';
import '../constants/app_colors.dart';
import '../models/dog.dart';
import '../models/user_profile.dart';
import '../models/intake_request.dart';
import '../models/dog_link_request.dart';
import '../services/data_service.dart';
import '../models/consents.dart';
import 'edit_dog_screen.dart';
import '../services/service_locator.dart';
import '../services/no_connection_exception.dart';
import '../services/notification_service.dart';
import '../services/offline_prefetch_service.dart';
import '../widgets/badged_action_icon.dart';
import '../widgets/grouped_section.dart';
import '../widgets/no_connection_widget.dart';
import '../widgets/skeleton_loaders.dart';
import 'dog_home_screen.dart';
import 'profile_screen.dart';
import 'add_dog_screen.dart';
import 'booking_form_screen.dart';
import 'link_dog_screen.dart';
import 'booking_requests_screen.dart';
import 'staff_notifications_screen.dart';
import 'feed_screen.dart';
import 'boarding_request_list_screen.dart';
import 'unified_dashboard_screen.dart';
import 'client_dashboard_screen.dart';
import 'query_list_screen.dart';
import 'closure_days_screen.dart';
import 'my_calendar_screen.dart';
import 'vaccinations_screen.dart';
import 'staff_availability_screen.dart';
import 'staff_management_screen.dart';
import 'compliance_screen.dart';
import 'inquiry_list_screen.dart';
import 'fleet_screen.dart';
import 'facility_defects_screen.dart';
import 'incidents_screen.dart';
import 'incident_detail_screen.dart';
import 'my_payments_screen.dart';
import 'customer_payments_screen.dart';
import 'dashboard/dashboard_counts.dart';

class HomeScreen extends StatefulWidget {
  final String? scrollToPostId;

  /// Deep-link target set by notification taps.
  /// Values: 'requests', 'boarding_requests', 'booking_forms', 'queries', 'inquiries', 'incident', 'dogs', 'feed'
  final String? initialRoute;

  /// Optional payload for the deep link (e.g. a dog ID or request ID).
  final String? routePayload;

  const HomeScreen({super.key, this.scrollToPostId, this.initialRoute, this.routePayload});

  /// Whether the app opens on the Dashboard tab. Everyone lands there — the
  /// roster for staff, today-and-next-visit for owners — unless a push opened
  /// the app for something else. A feed push carries no route, only the post
  /// to show, and used to be sent to the Dashboard with everything else: the
  /// "New photo of Bella" notification opened a calendar.
  bool get opensOnDashboard =>
      scrollToPostId == null &&
      (initialRoute == null ||
          initialRoute == 'schedule_change' ||
          initialRoute == 'schedule_reminder');

  @override
  State<HomeScreen> createState() => _HomeScreenState();
}

class _HomeScreenState extends State<HomeScreen> with WidgetsBindingObserver {
  final DataService _dataService = getIt<DataService>();
  // final AuthService _authService = AuthService(); // Removed unused
  final NotificationService _notificationService = NotificationService();
  
  List<Dog> _allDogs = [];
  List<Dog> _filteredDogs = [];
  List<IntakeRequest> _myIntakeRequests = [];
  List<DogLinkRequest> _myLinkRequests = [];
  bool _loadingDogs = true;
  bool _isOffline = false;
  final TextEditingController _searchController = TextEditingController();

  bool _isStaff = false;
  bool _isSuperuser = false;
  int? _myUserId;
  List<String> _dashboardLayout = const [];
  bool _canAssignDogs = false;
  bool _canAddFeedMedia = false;
  bool _canManageRequests = false;
  bool _canReplyQueries = false;
  bool _canManageStaff = false;
  bool _canViewInquiries = false;
  bool _canManageVehicles = false;
  bool _canManagePayments = false;
  bool _canManageBoarding = false;
  bool _canManageCompliance = false;
  int _currentIndex = 1;

  /// Every inbox count in the app — the badges beside the bell, the drawer
  /// and the dashboard's Action Items all read this one object, so acting on
  /// something from any of them updates the others.
  late final DashboardCounts _counts = DashboardCounts(
    dataService: _dataService,
    isStaff: false,
  )..addListener(_onCountsChanged);

  /// What the staff dashboard remembers across tab switches (its State is
  /// rebuilt each time the tab is shown).
  final DashboardSession _dashboardSession = DashboardSession();

  int get _pendingRequestCount => _counts.pendingRequestCount;
  int get _unresolvedQueryCount => _counts.unresolvedQueryCount;
  int get _unreadInquiryCount => _counts.unreadInquiryCount;
  int get _pendingBookingFormCount => _counts.pendingBookingFormCount;

  void _onCountsChanged() {
    if (mounted) setState(() {});
  }
  StreamSubscription<Map<String, dynamic>>? _pushSubscription;
  String _appVersion = '';
  final GlobalKey<UnifiedDashboardScreenState> _dashboardKey = GlobalKey();
  final GlobalKey<ScaffoldState> _scaffoldKey = GlobalKey();
  final GlobalKey<NavigatorState> _paneNavKey = GlobalKey<NavigatorState>();
  bool _initialRouteHandled = false;
  bool _feedLinkShown = false;

  /// Push [route] on the pane navigator when the sidebar layout is active, so
  /// the menu stays visible beside the opened page; on phones this is the
  /// root navigator and pages cover the screen exactly as before. Screens
  /// deeper in the tree don't need this — their own contexts already resolve
  /// to the pane navigator.
  Future<T?> _push<T>(Route<T> route) {
    final pane = _isWideLayout ? _paneNavKey.currentState : null;
    return (pane ?? Navigator.of(context)).push(route);
  }

  /// Wide layouts (tablet landscape / desktop) get a persistent sidebar in
  /// place of the modal drawer and bottom navigation bar.
  bool get _isWideLayout => MediaQuery.of(context).size.width >= 1000;

  /// Menu tiles close the drawer when tapped. As a persistent sidebar the
  /// drawer route doesn't exist, so there is nothing to pop.
  void _closeDrawer() {
    final scaffold = _scaffoldKey.currentState;
    if (scaffold != null && scaffold.isDrawerOpen) scaffold.closeDrawer();
  }

  // Staff filter for dashboard navigation
  int? _dogGroupsStaffFilter;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _loadDogs();
    _checkStaffStatus();
    _loadAppVersion();
    // A push arriving while the app is open means a badge is stale: recount
    // rather than wait for the next resume.
    _pushSubscription = _notificationService.foregroundMessages.listen((_) => _loadInboxCounts());
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _pushSubscription?.cancel();
    _counts.removeListener(_onCountsChanged);
    _counts.dispose();
    _searchController.dispose();
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      if (_isOffline) _refresh();
      _refreshPermissionsOnResume();
      // The inbox badges must be right the moment the app is picked up.
      _loadInboxCounts();
      // Re-warm the offline caches on foreground (throttled inside the
      // service), e.g. a staff member checking the app before setting off.
      if (_isStaff) getIt<OfflinePrefetchService>().prefetchForToday();
    }
  }

  Future<void> _loadAppVersion() async {
    final info = await PackageInfo.fromPlatform();
    if (mounted) {
      setState(() {
        _appVersion = 'v${info.version} (${info.buildNumber})';
      });
    }
  }

  Future<void> _loadDogs() async {
    if (!mounted) return;
    // Only show loading spinner on initial load, not on refresh
    final isInitialLoad = _allDogs.isEmpty;

    // Seed from the offline cache so the list renders instantly instead of
    // spinning while a (possibly doomed) network request runs; the fresh
    // result below replaces it when it arrives.
    if (isInitialLoad) {
      final cached = _dataService.cachedDogs();
      if (cached != null && mounted) {
        final dogs = cached.data
          ..sort((a, b) => a.name.toLowerCase().compareTo(b.name.toLowerCase()));
        setState(() {
          _allDogs = dogs;
          _filteredDogs = _applyFilter(_searchController.text);
        });
      }
    }

    setState(() {
      if (isInitialLoad && _allDogs.isEmpty) _loadingDogs = true;
      _isOffline = false;
    });

    try {
      final dogs = await _dataService.getDogs();
      // Alphabetical sort
      dogs.sort((a, b) => a.name.toLowerCase().compareTo(b.name.toLowerCase()));

      // With no dogs attached, the empty state offers the booking form — so
      // check whether the owner already has a submission in flight.
      List<IntakeRequest> intakeRequests = _myIntakeRequests;
      List<DogLinkRequest> linkRequests = _myLinkRequests;
      if (dogs.isEmpty) {
        try {
          intakeRequests = await _dataService.getIntakeRequests();
        } catch (_) {
          intakeRequests = [];
        }
        try {
          linkRequests = await _dataService.getDogLinkRequests();
        } catch (_) {
          linkRequests = [];
        }
      }

      if (mounted) {
        setState(() {
          _allDogs = dogs;
          _myIntakeRequests = intakeRequests;
          _myLinkRequests = linkRequests;
          _loadingDogs = false;
          // Re-apply filter if search text exists
          _filteredDogs = _applyFilter(_searchController.text);
        });
      }
    } catch (e) {
      if (mounted) {
        final offline = NoConnectionException.isNetworkError(e);
        setState(() {
          _loadingDogs = false;
          _isOffline = offline;
        });
        if (!offline) {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(content: Text('Failed to load dogs: $e')),
          );
        }
      }
    }
  }

  void _filterDogs(String query) {
    final filtered = _applyFilter(query);
    setState(() {
      _filteredDogs = filtered;
    });
  }

  List<Dog> _applyFilter(String query) {
    if (query.isEmpty) {
      return _allDogs;
    }
    final lowerQuery = query.toLowerCase();
    return _allDogs.where((dog) {
      if (dog.name.toLowerCase().contains(lowerQuery)) return true;
      if (dog.allOwners.any((owner) => owner.matches(lowerQuery))) return true;
      return false;
    }).toList();
  }

  /// Copies the server's permission flags into state. Menu entries and
  /// action buttons are gated on these, so they must mirror the profile.
  void _applyPermissions(UserProfile profile) {
    setState(() {
      _isStaff = profile.isStaff;
      _isSuperuser = profile.isSuperuser;
      _myUserId = profile.userId;
      _dashboardLayout = profile.dashboardLayout;
      _canAssignDogs = profile.canAssignDogs;
      _canAddFeedMedia = profile.canAddFeedMedia;
      _canManageRequests = profile.canManageRequests;
      _canReplyQueries = profile.canReplyQueries;
      _canManageStaff = profile.canManageStaff;
      _canViewInquiries = profile.canViewInquiries;
      _canManageVehicles = profile.canManageVehicles;
      _canManagePayments = profile.canManagePayments;
      _canManageBoarding = profile.canManageBoarding;
      _canManageCompliance = profile.canManageCompliance;
    });
    _counts.updatePermissions(
      isStaff: profile.isStaff,
      canViewInquiries: profile.canViewInquiries,
      canManageRequests: profile.canManageRequests,
      canManageBoarding: profile.canManageBoarding,
      canManageStaff: profile.canManageStaff || profile.isSuperuser,
    );
  }

  /// Re-read permissions when the app comes back to the foreground, so a
  /// flag a manager has just revoked (e.g. `can_manage_staff`, which shows
  /// pay) disappears from the menu without a restart or re-login. The
  /// server enforces every flag per request regardless; this only keeps
  /// the UI honest. Quiet on failure: the startup path already handles the
  /// offline state, and a stale menu is not worth a snackbar.
  Future<void> _refreshPermissionsOnResume() async {
    try {
      final profile = await _dataService.getProfile();
      if (mounted) _applyPermissions(profile);
    } catch (_) {
      // Offline or transient error: keep the last known flags.
    }
  }

  Future<void> _checkStaffStatus() async {
    try {
      final profile = await _dataService.getProfile();
      if (mounted) {
        _applyPermissions(profile);
        // Everyone lands on their Dashboard (unless a deep link overrides).
        // Done here rather than as the index default so the tab's body is
        // built for the right role from the start.
        if (widget.opensOnDashboard && _currentIndex == 1) {
          setState(() => _currentIndex = 2);
        }
        // Load pending requests count and subscribe to notifications
        if (profile.isStaff) {
          // Warm the offline caches (route + dog photos) while on WiFi, so
          // the app keeps working through signal dead zones mid-route.
          getIt<OfflinePrefetchService>().prefetchForToday();
        }
        // Counts load alongside; a notification tap must not wait behind
        // them, nor be lost because the topic call failed.
        _loadInboxCounts();
        // Handle deep-link navigation after permissions are known
        _handleInitialRoute();
        try {
          if (profile.isStaff) {
            await _notificationService.subscribeToTopic('staff_notifications');
          } else {
            await _notificationService.unsubscribeFromTopic('staff_notifications');
          }
        } catch (e) {
          debugPrint('Staff topic subscription failed: $e');
        }
      }
    } catch (e) {
      if (mounted) {
        if (NoConnectionException.isNetworkError(e)) {
          // Only block the app when there's nothing cached to show; a cold
          // profile cache alone mustn't blank out a cached dogs list.
          if (_allDogs.isEmpty) setState(() => _isOffline = true);
        } else {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(content: Text('Failed to check staff status: $e'), backgroundColor: AppColors.error),
          );
        }
      }
    }
  }

  /// Every count shown beside the bell, in parallel. Called on resume and
  /// whenever a push lands in the foreground, so the badges are never older
  /// than the last time the phone was looked at.
  Future<void> _loadInboxCounts() => _counts.refreshInbox();

  void _refresh() {
    _loadDogs();
    _loadInboxCounts();
  }

  /// Pushes about a day's changes land on the Dashboard tab.
  bool get _opensDashboard =>
      widget.initialRoute == 'schedule_change' || widget.initialRoute == 'schedule_reminder';

  /// The day a schedule push is about (its `date`), or null.
  DateTime? get _deepLinkDate =>
      _opensDashboard ? DateTime.tryParse(widget.routePayload ?? '') : null;

  /// Navigate to the deep-link target screen after profile/permissions are loaded.
  void _handleInitialRoute() {
    if (_initialRouteHandled || widget.initialRoute == null) return;
    _initialRouteHandled = true;

    // Delay slightly to let the widget tree settle
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      switch (widget.initialRoute) {
        case 'requests':
          // Staff: the requests inbox. An owner gets here from the push that
          // says their own request was decided — the staff inbox would show
          // them "No pending requests", so take them to the decision.
          if (_isStaff) {
            _openPendingRequests();
          } else {
            _openOwnerRequestDecision(widget.routePayload);
          }
          break;
        case 'boarding_requests':
          _push(
            MaterialPageRoute(
              builder: (_) => BoardingRequestListScreen(
                isStaff: _isStaff,
                canManageBoarding: _canManageBoarding,
              ),
            ),
          );
          break;
        case 'queries':
          _push(
            MaterialPageRoute(
              builder: (_) => QueryListScreen(
                isStaff: _isStaff,
                canReplyQueries: _canReplyQueries,
              ),
            ),
          );
          break;
        case 'inquiries':
          // Website enquiries are for staff holding the flag only.
          if (_isStaff && _canViewInquiries) _openInquiries();
          break;
        case 'booking_forms':
          _openBookingForms();
          break;
        case 'day_off':
          // A manager's "day off requested" and a staff member's decision
          // both live on the Time Off tab.
          if (_isStaff) _openAvailability(timeOff: true);
          break;
        case 'incident':
          // Staff-only: an owner tapping through (they never get the push, but
          // be certain) lands nowhere rather than on an incident.
          if (!_isStaff) break;
          final incidentId = int.tryParse(widget.routePayload ?? '');
          _push(
            MaterialPageRoute(
              builder: (_) => incidentId != null
                  ? IncidentDetailScreen(incidentId: incidentId)
                  : const IncidentsScreen(),
            ),
          );
          break;
        case 'dogs':
          // If a specific dog ID was provided and we have the dog data, navigate to it
          final dogId = widget.routePayload;
          if (dogId != null && _allDogs.isNotEmpty) {
            final dog = _allDogs.where((d) => d.id.toString() == dogId).firstOrNull;
            if (dog != null) {
              _push(
                MaterialPageRoute(
                  builder: (_) => DogHomeScreen(dog: dog, isStaff: _isStaff),
                ),
              );
              break;
            }
          }
          // Otherwise just switch to dogs tab
          setState(() => _currentIndex = 0);
          break;
        case 'vaccinations':
        case 'vaccination_certificate':
          // A vaccination reminder: the dog's vaccinations screen, with the
          // attach sheet already open when it is the certificate being asked
          // for. Without the dog loaded yet, the dogs tab is the fallback.
          final dog = _allDogs.where((d) => d.id.toString() == widget.routePayload).firstOrNull;
          if (dog != null) {
            _push(
              MaterialPageRoute(
                builder: (_) => VaccinationsScreen(
                  dog: dog,
                  isStaff: _isStaff,
                  attachCertificate: widget.initialRoute == 'vaccination_certificate' && !_isStaff,
                ),
              ),
            );
            break;
          }
          setState(() => _currentIndex = 0);
          break;
        case 'dog_details':
          // A licence-details reminder: the owner lands in the dog's details
          // form; staff (who never get it) on the profile.
          final detailsDog = _allDogs.where((d) => d.id.toString() == widget.routePayload).firstOrNull;
          if (detailsDog != null) {
            if (_isStaff) {
              _push(MaterialPageRoute(
                builder: (_) => DogHomeScreen(dog: detailsDog, isStaff: true),
              ));
            } else {
              _completeDetails(detailsDog);
            }
            break;
          }
          setState(() => _currentIndex = 0);
          break;
        case 'feed':
          setState(() => _currentIndex = 1);
          break;
        case 'schedule_change':
          // Staff: the Dashboard opens on the date itself (initialDate).
          break;
        case 'schedule_reminder':
          if (!_isStaff) {
            _push(MaterialPageRoute(
              builder: (_) => MyCalendarScreen(initialDay: _deepLinkDate),
            ));
          }
          break;
        case 'payments':
          // Staff payment managers land on the management screen; owners on
          // their own invoice list (optionally straight into one invoice).
          if (_isStaff && _canManagePayments) {
            _push(
              MaterialPageRoute(builder: (_) => const CustomerPaymentsScreen()),
            );
          } else {
            final invoiceId = int.tryParse(widget.routePayload ?? '');
            _push(
              MaterialPageRoute(
                builder: (_) => MyPaymentsScreen(openInvoiceId: invoiceId),
              ),
            );
          }
          break;
        case 'customer_payments':
          if (_isStaff && _canManagePayments) {
            _push(
              MaterialPageRoute(builder: (_) => const CustomerPaymentsScreen()),
            );
          }
          break;
      }
    });
  }



  /// An owner tapped "your request was approved/denied". The decision shows
  /// on the dog's profile (calendar plus its requests list), so open that
  /// dog: the one the request names when the push carried its id, else the
  /// only dog. With several dogs and no id, My Calendar shows them all.
  Future<void> _openOwnerRequestDecision(String? requestId) async {
    var dogs = _allDogs;
    if (dogs.isEmpty) {
      try {
        dogs = await _dataService.getDogs();
      } catch (_) {
        dogs = const [];
      }
    }
    if (!mounted) return;
    Dog? dog = dogs.length == 1 ? dogs.first : null;
    final id = int.tryParse(requestId ?? '');
    if (dog == null && id != null && dogs.isNotEmpty) {
      try {
        final requests = await _dataService.getDateChangeRequests();
        final request = requests.where((r) => r.id == id).firstOrNull;
        if (request != null) {
          dog = dogs.where((d) => d.id == request.dogId).firstOrNull;
        }
      } catch (_) {
        // Fall through to the calendar.
      }
      if (!mounted) return;
    }
    if (dog != null) {
      await _push(MaterialPageRoute(builder: (_) => DogHomeScreen(dog: dog!, isStaff: false)));
    } else {
      await _push(MaterialPageRoute(builder: (_) => const MyCalendarScreen()));
    }
  }

  Future<void> _addDog() async {
    final result = await _push(
      MaterialPageRoute(builder: (_) => const AddDogScreen()),
    );
    if (result == true) {
      _refresh();
    }
  }

  Future<void> _openBookingForm() async {
    final submitted = await _push<bool>(
      MaterialPageRoute(builder: (_) => const BookingFormScreen()),
    );
    if (submitted == true) _refresh();
  }

  Future<void> _openLinkDog() async {
    final submitted = await _push<bool>(
      MaterialPageRoute(builder: (_) => const LinkDogScreen()),
    );
    if (submitted == true) _refresh();
  }

  Future<void> _openAvailability({bool timeOff = false}) async {
    await _push(
      MaterialPageRoute(
        builder: (_) => StaffAvailabilityScreen(
          canAssignDogs: _canAssignDogs,
          canManageStaff: _canManageStaff || _isSuperuser,
          initialTab: timeOff ? StaffAvailabilityScreen.timeOffTab : 0,
        ),
      ),
    );
    _counts.reloadPendingDayOffCount();
  }

  Future<void> _openBookingForms() async {
    final changed = await _push<bool>(
      MaterialPageRoute(builder: (_) => BookingRequestsScreen(isStaff: _isStaff)),
    );
    if (changed == true) {
      _refresh();
    } else {
      _counts.reloadPendingBookingFormCount();
    }
  }

  Future<void> _openQueries() async {
    await _push(
      MaterialPageRoute(
        builder: (_) => QueryListScreen(
          isStaff: _isStaff,
          canReplyQueries: _canReplyQueries,
        ),
      ),
    );
    _counts.reloadUnresolvedQueryCount();
  }

  Future<void> _openInquiries() async {
    await _push(
      MaterialPageRoute(builder: (_) => const InquiryListScreen()),
    );
    _counts.reloadUnreadInquiryCount();
  }

  Future<void> _openPendingRequests() async {
    await _push(
      MaterialPageRoute(
        builder: (_) => StaffNotificationsScreen(
          canManageRequests: _canManageRequests,
          canManageBoarding: _canManageBoarding,
        ),
      ),
    );
    _counts.reloadPendingRequestCount();
  }

  Future<void> _onNavTap(int index) async {
    // Selecting a destination while a page is open in the pane returns to the
    // tab itself first (the pane navigator only exists on wide layouts).
    _paneNavKey.currentState?.popUntil((route) => route.isFirst);
    // If non-staff user with a single dog taps "My Dogs", go straight to dog profile
    if (index == 0 && !_isStaff && !_loadingDogs && _allDogs.length == 1) {
      final result = await _push(
        MaterialPageRoute(
          builder: (_) => DogHomeScreen(dog: _allDogs.first, isStaff: false),
        ),
      );
      // The profile is where a single-dog owner attaches a certificate or
      // edits the dog, and they have no list to pull down on.
      if (result == 'deleted') {
        _refresh();
      } else {
        _loadDogs();
      }
      return;
    }
    setState(() {
      // The post a notification opened the feed on is shown once: leaving
      // the feed and coming back gives the ordinary newest-first list.
      if (_currentIndex == 1 && index != 1) _feedLinkShown = true;
      _currentIndex = index;
      if (index != 2) _dogGroupsStaffFilter = null;
    });
    if (_isOffline) _refresh();
  }

  @override
  Widget build(BuildContext context) {
    final isWide = _isWideLayout;
    // Full-screen offline block only when there is truly nothing to show —
    // with a warm cache the app keeps working offline (saved data).
    final body = _isOffline && _allDogs.isEmpty
        ? NoConnectionWidget(onRetry: _refresh)
        : _currentIndex == 0
            ? _buildDogsView()
            : _currentIndex == 1
                ? FeedScreen(
                    isStaff: _isStaff,
                    canAddFeedMedia: _canAddFeedMedia,
                    scrollToPostId: _feedLinkShown ? null : widget.scrollToPostId,
                  )
                // Both roles have a Dashboard tab; only staff get the roster.
                : !_isStaff
                    ? ClientDashboardScreen(
                        dogs: _allDogs,
                        // Its tiles read the dogs loaded here (the
                        // certificate nag above all), so anything done from
                        // the dashboard has to refresh them.
                        onDogsChanged: _loadDogs,
                        onSwitchToFeed: () => setState(() => _currentIndex = 1),
                      )
                    : UnifiedDashboardScreen(
                    key: _dashboardKey,
                    canAssignDogs: _canAssignDogs,
                    canManageRequests: _canManageRequests,
                    canReplyQueries: _canReplyQueries,
                    canViewInquiries: _canViewInquiries,
                    canAddFeedMedia: _canAddFeedMedia,
                    canManageVehicles: _canManageVehicles,
                    canManagePayments: _canManagePayments,
                    canManageBoarding: _canManageBoarding,
                    canManageStaff: _canManageStaff,
                    isStaff: _isStaff,
                    isSuperuser: _isSuperuser,
                    myUserId: _myUserId,
                    dashboardLayout: _dashboardLayout,
                    onDashboardLayoutChanged: (ids) => setState(() => _dashboardLayout = ids),
                    initialStaffId: _dogGroupsStaffFilter,
                    initialDate: _deepLinkDate,
                    session: _dashboardSession,
                    counts: _counts,
                    onSwitchToFeed: () => setState(() => _currentIndex = 1),
                  );
    return UpgradeAlert(
      shouldPopScope: () => true,
      child: Scaffold(
      key: _scaffoldKey,
      appBar: AppBar(
        title: GestureDetector(
          onTap: () => setState(() => _currentIndex = 1),
          child: Image.asset('assets/logo.png', height: 32),
        ),
        // Staff inbox: every way a client reaches the business sits beside
        // the bell with its own unread count, so nothing waits in a drawer.
        actions: [
          if (_isStaff) ...[
            BadgedActionIcon(
              icon: PiconsDuotone.chats,
              count: _unresolvedQueryCount,
              tooltip: 'Contact Staff',
              onPressed: _openQueries,
            ),
            BadgedActionIcon(
              icon: PiconsDuotone.clipboardText,
              count: _pendingBookingFormCount,
              tooltip: 'Booking Forms',
              onPressed: _openBookingForms,
            ),
            if (_canViewInquiries)
              BadgedActionIcon(
                icon: PiconsDuotone.envelope,
                count: _unreadInquiryCount,
                tooltip: 'Website Inquiries',
                onPressed: _openInquiries,
              ),
            BadgedActionIcon(
              icon: PiconsDuotone.bell,
              count: _pendingRequestCount,
              tooltip: 'Requests',
              onPressed: _openPendingRequests,
            ),
            const SizedBox(width: 4),
          ],
        ],
      ),
      drawer: isWide ? null : _buildDrawer(),
      floatingActionButton: _currentIndex == 0 && _isStaff
          ? FloatingActionButton.extended(
              onPressed: _addDog,
              icon: Picon(PiconsDuotone.plus),
              label: const Text('Add Dog'),
            )
          : null,
      bottomNavigationBar: isWide
          ? null
          : Container(
              decoration: BoxDecoration(
                color: Theme.of(context).bottomNavigationBarTheme.backgroundColor,
                border: Border(
                  top: BorderSide(
                    color: Theme.of(context).dividerTheme.color ?? AppColors.iosSeparator,
                    width: 0.5,
                  ),
                ),
              ),
              child: BottomNavigationBar(
                currentIndex: _currentIndex,
                onTap: _onNavTap,
                items: [
                  BottomNavigationBarItem(
                    icon: Picon(PiconsDuotone.pawPrint),
                    label: _isStaff ? 'All Dogs' : (_allDogs.length == 1 ? _allDogs.first.name : 'My Dogs'),
                  ),
                  BottomNavigationBarItem(
                    icon: Picon(PiconsDuotone.images),
                    label: 'Feed',
                  ),
                  BottomNavigationBarItem(
                    icon: Picon(PiconsDuotone.squaresFour),
                    label: 'Dashboard',
                  ),
                ],
              ),
            ),
      body: isWide
          ? Row(
              children: [
                _buildSidebar(),
                // Pushed pages open INSIDE this pane-scoped navigator, so the
                // sidebar persists on every page; each page's AppBar back
                // button unwinds nested navigation as usual. The live tab
                // content is the pane's root page — the pages API keeps it
                // rebuilding with this State, unlike an onGenerateRoute
                // initial route, which is built once and would go stale.
                Expanded(
                  child: NavigatorPopHandler(
                    onPopWithResult: (result) =>
                        _paneNavKey.currentState?.maybePop(),
                    child: Navigator(
                      key: _paneNavKey,
                      onDidRemovePage: (page) {},
                      pages: [
                        MaterialPage(
                          key: const ValueKey('pane-root'),
                          child: body,
                        ),
                      ],
                    ),
                  ),
                ),
              ],
            )
          : body,
    ),
    );
  }

  Widget _drawerChevron() => Picon(
        PiconsDuotone.caretRight,
        size: 16,
        color: Theme.of(context).colorScheme.onSurfaceVariant,
      );

  Widget _drawerBadge(int count) => Container(
        padding: const EdgeInsets.all(4),
        decoration: BoxDecoration(
          color: AppColors.error,
          borderRadius: BorderRadius.circular(10),
        ),
        constraints: const BoxConstraints(minWidth: 18, minHeight: 18),
        child: Text(
          '$count',
          style: const TextStyle(color: Colors.white, fontSize: 10, fontWeight: FontWeight.bold),
          textAlign: TextAlign.center,
        ),
      );

  Widget _buildDrawer() => Drawer(child: _menuList());

  /// The always-visible wide-layout counterpart of the drawer, with the
  /// bottom-nav destinations folded in at the top.
  Widget _buildSidebar() {
    return Material(
      color: Theme.of(context).colorScheme.surface,
      child: Container(
        width: 300,
        decoration: BoxDecoration(
          border: Border(
            right: BorderSide(
              color: Theme.of(context).dividerTheme.color ?? AppColors.iosSeparator,
              width: 0.5,
            ),
          ),
        ),
        child: SafeArea(child: _menuList(sidebar: true)),
      ),
    );
  }

  Widget _navTile(int index, Object icon, String label) => ListTile(
        leading: Picon(icon),
        title: Text(label),
        selected: _currentIndex == index,
        onTap: () => _onNavTap(index),
      );

  Widget _menuList({bool sidebar = false}) {
    return ListView(
        padding: EdgeInsets.zero,
        children: [
          // The sidebar sits beside the app bar's logo, so the drawer's
          // header would just repeat it — navigation tiles go there instead.
          if (sidebar)
            GroupedSection(
              children: [
                _navTile(0, PiconsDuotone.pawPrint,
                    _isStaff ? 'All Dogs' : (_allDogs.length == 1 ? _allDogs.first.name : 'My Dogs')),
                _navTile(1, PiconsDuotone.images, 'Feed'),
                _navTile(2, PiconsDuotone.squaresFour, 'Dashboard'),
              ],
            )
          else
          DrawerHeader(
            decoration: BoxDecoration(
              color: Theme.of(context).colorScheme.surface,
              border: Border(
                bottom: BorderSide(
                  color: Theme.of(context).dividerTheme.color ?? AppColors.iosSeparator,
                  width: 0.5,
                ),
              ),
            ),
            child: Center(
              child: Image.asset('assets/logo.png', height: 48),
            ),
          ),
          GroupedSection(
            children: [
              ListTile(
                leading: Stack(
                  clipBehavior: Clip.none,
                  children: [
                    Picon(PiconsDuotone.chats),
                    if (_unresolvedQueryCount > 0)
                      Positioned(
                        right: -6,
                        top: -6,
                        child: _drawerBadge(_unresolvedQueryCount),
                      ),
                  ],
                ),
                title: const Text('Contact Staff'),
                trailing: _drawerChevron(),
                onTap: () {
                  _closeDrawer();
                  _openQueries();
                },
              ),
              ListTile(
                leading: Stack(
                  clipBehavior: Clip.none,
                  children: [
                    Picon(PiconsDuotone.clipboardText),
                    if (_pendingBookingFormCount > 0)
                      Positioned(
                        right: -6,
                        top: -6,
                        child: _drawerBadge(_pendingBookingFormCount),
                      ),
                  ],
                ),
                title: const Text('Booking Forms'),
                trailing: _drawerChevron(),
                onTap: () {
                  _closeDrawer();
                  _openBookingForms();
                },
              ),
              if (_isStaff && _canViewInquiries)
                ListTile(
                  leading: Stack(
                    clipBehavior: Clip.none,
                    children: [
                      Picon(PiconsDuotone.envelope),
                      if (_unreadInquiryCount > 0)
                        Positioned(
                          right: -6,
                          top: -4,
                          child: _drawerBadge(_unreadInquiryCount),
                        ),
                    ],
                  ),
                  title: const Text('Website Inquiries'),
                  trailing: _drawerChevron(),
                  onTap: () {
                    _closeDrawer();
                    _openInquiries();
                  },
                ),
              if (_isStaff)
                ListTile(
                  leading: Picon(PiconsDuotone.van),
                  title: const Text('Fleet'),
                  trailing: _drawerChevron(),
                  onTap: () {
                    _closeDrawer();
                    _push(
                      MaterialPageRoute(
                        builder: (_) => FleetScreen(canManageVehicles: _canManageVehicles),
                      ),
                    );
                  },
                ),
              if (_isStaff)
                ListTile(
                  leading: Picon(PiconsDuotone.firstAidKit),
                  title: const Text('Incidents'),
                  trailing: _drawerChevron(),
                  onTap: () {
                    _closeDrawer();
                    _push(
                      MaterialPageRoute(
                        builder: (_) => const IncidentsScreen(),
                      ),
                    );
                  },
                ),
              if (_isStaff)
                ListTile(
                  leading: Picon(PiconsDuotone.wrench),
                  title: const Text('Site Defects'),
                  trailing: _drawerChevron(),
                  onTap: () {
                    _closeDrawer();
                    _push(
                      MaterialPageRoute(
                        builder: (_) => const FacilityDefectsScreen(),
                      ),
                    );
                  },
                ),
              if (!_isStaff)
                ListTile(
                  leading: Picon(PiconsDuotone.currencyGbp),
                  title: const Text('My Payments'),
                  trailing: _drawerChevron(),
                  onTap: () {
                    _closeDrawer();
                    _push(
                      MaterialPageRoute(builder: (_) => const MyPaymentsScreen()),
                    );
                  },
                ),
              if (_isStaff && _canManagePayments)
                ListTile(
                  leading: Picon(PiconsDuotone.currencyGbp),
                  title: const Text('Customer Payments'),
                  trailing: _drawerChevron(),
                  onTap: () {
                    _closeDrawer();
                    _push(
                      MaterialPageRoute(builder: (_) => const CustomerPaymentsScreen()),
                    );
                  },
                ),
              if (_isStaff && (_canManageStaff || _isSuperuser))
                ListTile(
                  leading: Picon(PiconsDuotone.usersThree),
                  title: const Text('Staff Management'),
                  trailing: _drawerChevron(),
                  onTap: () {
                    _closeDrawer();
                    _push(
                      MaterialPageRoute(
                        builder: (_) => const StaffManagementScreen(),
                      ),
                    );
                  },
                ),
              if (_isStaff)
                ListTile(
                  leading: Picon(PiconsDuotone.shieldCheck),
                  title: const Text('Safety & Compliance'),
                  trailing: _drawerChevron(),
                  onTap: () {
                    _closeDrawer();
                    _push(
                      MaterialPageRoute(
                        builder: (_) => ComplianceScreen(
                          canManage: _canManageCompliance || _isSuperuser,
                        ),
                      ),
                    );
                  },
                ),
              if (_isStaff)
                ListTile(
                  // Badged for managers while a day-off request waits on
                  // them; the tap then opens straight on Time Off.
                  leading: Stack(
                    clipBehavior: Clip.none,
                    children: [
                      Picon(PiconsDuotone.clock),
                      if (_counts.pendingDayOffCount > 0)
                        Positioned(
                          right: -6,
                          top: -6,
                          child: _drawerBadge(_counts.pendingDayOffCount),
                        ),
                    ],
                  ),
                  title: const Text('My Availability'),
                  subtitle: _counts.pendingDayOffCount > 0
                      ? Text(_counts.pendingDayOffCount == 1
                          ? '1 day off request to approve'
                          : '${_counts.pendingDayOffCount} day off requests to approve')
                      : null,
                  trailing: _drawerChevron(),
                  onTap: () {
                    _closeDrawer();
                    _openAvailability(timeOff: _counts.pendingDayOffCount > 0);
                  },
                ),
              ListTile(
                leading: Picon(PiconsDuotone.calendarCheck),
                title: const Text('My Calendar'),
                trailing: _drawerChevron(),
                onTap: () {
                  _closeDrawer();
                  _push(
                    MaterialPageRoute(
                      builder: (_) => const MyCalendarScreen(),
                    ),
                  );
                },
              ),
              ListTile(
                leading: Picon(PiconsDuotone.calendarX),
                title: const Text('Holidays & Closures'),
                trailing: _drawerChevron(),
                onTap: () {
                  _closeDrawer();
                  _push(
                    MaterialPageRoute(
                      builder: (_) => ClosureDaysScreen(isStaff: _isStaff),
                    ),
                  );
                },
              ),
            ],
          ),
          GroupedSection(
            children: [
              ListTile(
                leading: Picon(PiconsDuotone.user),
                title: const Text('Profile'),
                trailing: _drawerChevron(),
                onTap: () {
                  _closeDrawer();
                  _push(
                    MaterialPageRoute(builder: (_) => const ProfileScreen()),
                  );
                },
              ),
            ],
          ),
          if (_appVersion.isNotEmpty)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 16),
              child: Text(
                _appVersion,
                textAlign: TextAlign.center,
                style: Theme.of(context).textTheme.labelSmall?.copyWith(
                      color: Theme.of(context).colorScheme.onSurfaceVariant,
                    ),
              ),
            ),
        ],
    );
  }


  Widget _emptyStateChoice({
    required PiconDuotoneData icon,
    required String title,
    required String body,
    required String buttonLabel,
    required VoidCallback onPressed,
  }) {
    return Card(
      margin: EdgeInsets.zero,
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Picon(icon, color: AppColors.primary, size: 22),
                const SizedBox(width: 8),
                Expanded(
                  child: Text(title, style: const TextStyle(fontWeight: FontWeight.bold, fontSize: 15)),
                ),
              ],
            ),
            const SizedBox(height: 6),
            Text(body, style: TextStyle(fontSize: 13, color: Colors.grey[700])),
            const SizedBox(height: 12),
            ElevatedButton(onPressed: onPressed, child: Text(buttonLabel)),
          ],
        ),
      ),
    );
  }

  Widget _buildDogsView() {
    if (_loadingDogs) {
      return const DogSkeletonList();
    }

    if (_allDogs.isEmpty) {
      final pendingIntake = _myIntakeRequests
          .where((r) => r.status == IntakeRequestStatus.pending)
          .firstOrNull;
      final pendingLink = _myLinkRequests
          .where((r) => r.status == IntakeRequestStatus.pending)
          .firstOrNull;
      final waiting = pendingIntake != null || pendingLink != null;
      return Center(
        child: SingleChildScrollView(
          padding: const EdgeInsets.symmetric(vertical: 24),
          child: Column(
          mainAxisAlignment: MainAxisAlignment.center,
          children: [
            Picon(PiconsDuotone.pawPrint, size: 64, color: Colors.grey[400]),
            const SizedBox(height: 16),
            Text(
              'No dogs yet!',
              style: TextStyle(fontSize: 18, color: Colors.grey[600]),
            ),
            const SizedBox(height: 8),
            if (_isStaff)
              const Text('Tap the button below to add your first dog.')
            else if (waiting) ...[
              if (pendingLink != null)
                Padding(
                  padding: const EdgeInsets.symmetric(horizontal: 32),
                  child: Text(
                    'Your request to link ${pendingLink.dogName} to your '
                    'account is waiting for staff to check.',
                    textAlign: TextAlign.center,
                  ),
                ),
              if (pendingIntake != null)
                Padding(
                  padding: const EdgeInsets.fromLTRB(32, 8, 32, 0),
                  child: Text(
                    'Your booking form for ${pendingIntake.dogNames} has been '
                    'submitted and is waiting for staff to review.',
                    textAlign: TextAlign.center,
                  ),
                ),
              const SizedBox(height: 16),
              TextButton.icon(
                onPressed: _openBookingForms,
                icon: Picon(PiconsDuotone.clipboardText),
                label: const Text('View My Requests'),
              ),
            ] else ...[
              // Two doors, side by side, so an existing client doesn't fill
              // in the new-dog form and hand staff a duplicate dog.
              Padding(
                padding: const EdgeInsets.fromLTRB(24, 8, 24, 0),
                child: ConstrainedBox(
                  constraints: const BoxConstraints(maxWidth: 480),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      _emptyStateChoice(
                        icon: PiconsDuotone.link,
                        title: 'My dog already comes to daycare',
                        body: 'Link your dog to this account and staff will '
                            'attach them for you.',
                        buttonLabel: 'Link My Dog',
                        onPressed: _openLinkDog,
                      ),
                      const SizedBox(height: 12),
                      _emptyStateChoice(
                        icon: PiconsDuotone.clipboardText,
                        title: 'New to Paws 4 Thought?',
                        body: 'Tell us about your dog on the New Dog Booking '
                            'Form and staff will confirm your place.',
                        buttonLabel: 'New Dog Booking Form',
                        onPressed: _openBookingForm,
                      ),
                    ],
                  ),
                ),
              ),
              const SizedBox(height: 8),
              TextButton.icon(
                onPressed: () {
                  _push(
                    MaterialPageRoute(
                      builder: (_) => QueryListScreen(isStaff: _isStaff),
                    ),
                  );
                },
                icon: Picon(PiconsDuotone.headset),
                label: const Text('Not sure? Contact Staff'),
              ),
            ],
          ],
        ),
        ),
      );
    }

    return Column(
      children: [
        if (_allDogs.length > 1)
          Padding(
            padding: const EdgeInsets.all(16.0),
            child: TextField(
              controller: _searchController,
              decoration: InputDecoration(
                hintText: _isStaff ? 'Search by dog or owner name...' : 'Search dogs...',
                prefixIcon: Picon(PiconsDuotone.magnifyingGlass),
                suffixIcon: _searchController.text.isNotEmpty
                    ? IconButton(
                        icon: Picon(PiconsDuotone.x),
                        tooltip: 'Clear search',
                        onPressed: () {
                          _searchController.clear();
                          _filterDogs('');
                        },
                      )
                    : null,
                contentPadding: const EdgeInsets.symmetric(vertical: 0, horizontal: 16),
              ),
              onChanged: _filterDogs,
            ),
          ),
        
        Expanded(
          child: _filteredDogs.isEmpty
              ? Center(
                  child: Text(
                    'No dogs found matching "${_searchController.text}"',
                    style: TextStyle(color: Colors.grey[600]),
                  ),
                )
              : RefreshIndicator.adaptive(
                  onRefresh: () async => _loadDogs(),
                  child: LayoutBuilder(
                    builder: (context, constraints) {
                      // Phones keep the familiar single-column cards; wide
                      // screens tile the dogs instead of stretching them.
                      if (constraints.maxWidth < 700) {
                        return ListView.builder(
                          padding: const EdgeInsets.fromLTRB(16, 0, 16, 16),
                          itemCount: _filteredDogs.length,
                          itemBuilder: (context, index) => _dogCard(_filteredDogs[index]),
                        );
                      }
                      return GridView.builder(
                        padding: const EdgeInsets.fromLTRB(16, 0, 16, 16),
                        gridDelegate: const SliverGridDelegateWithMaxCrossAxisExtent(
                          maxCrossAxisExtent: 340,
                          mainAxisSpacing: 16,
                          crossAxisSpacing: 16,
                          childAspectRatio: 0.85,
                        ),
                        itemCount: _filteredDogs.length,
                        itemBuilder: (context, index) => _dogCard(_filteredDogs[index], tiled: true),
                      );
                    },
                  ),
                ),
        ),
      ],
    );
  }

  /// The owner's undismissable nag: a red strip on the dog's card until a
  /// current vaccination certificate is on file. Tapping opens the attach
  /// sheet directly. Staff never see it — the dashboard's Dog health row is
  /// their view of the same list.
  Widget _certificateNag(Dog dog, {bool compact = false}) {
    final text = dog.certificateExpired
        ? (compact ? 'Certificate out of date' : 'Vaccination certificate out of date — tap to add the new one')
        : (compact ? 'Certificate needed' : 'Vaccination certificate needed — tap to add it');
    return _nagStrip(
      text: text,
      icon: PiconsDuotone.certificate,
      compact: compact,
      onTap: () => _attachCertificate(dog),
    );
  }

  /// The same strip for licence details the owner still owes
  /// (`Dog.needsDetails`); tapping opens the dog's details form.
  Widget _detailsNag(Dog dog, {bool compact = false}) {
    return _nagStrip(
      text: compact
          ? 'Details needed'
          : 'Still needed: ${licenceDetailList(dog.missingDetails)} — tap to add',
      icon: PiconsDuotone.sealCheck,
      compact: compact,
      onTap: () => _completeDetails(dog),
    );
  }

  Widget _nagStrip({
    required String text,
    required PiconDuotoneData icon,
    required bool compact,
    required VoidCallback onTap,
  }) {
    return Material(
      color: AppColors.error.withValues(alpha: 0.08),
      child: InkWell(
        onTap: onTap,
        child: Padding(
          padding: EdgeInsets.symmetric(horizontal: compact ? 12 : 16, vertical: compact ? 6 : 10),
          child: Row(
            children: [
              Picon(icon, size: compact ? 14 : 18, color: AppColors.error),
              const SizedBox(width: 8),
              Expanded(
                child: Text(
                  text,
                  maxLines: compact ? 1 : 2,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    color: AppColors.error,
                    fontSize: compact ? 12 : 13,
                    fontWeight: FontWeight.w600,
                  ),
                ),
              ),
              if (!compact) const Picon(PiconsDuotone.caretRight, size: 16, color: AppColors.error),
            ],
          ),
        ),
      ),
    );
  }

  Future<void> _attachCertificate(Dog dog) async {
    await _push(
      MaterialPageRoute(
        builder: (_) => VaccinationsScreen(dog: dog, isStaff: false, attachCertificate: true),
      ),
    );
    // The strip clears once the server says the certificate is on file.
    _loadDogs();
  }

  /// The edit form on the dog as the server has it now (the form saves what
  /// differs from the copy it opened with); an owner's save goes to staff.
  Future<void> _completeDetails(Dog dog) async {
    var fresh = dog;
    try {
      fresh = await _dataService.getDogById(dog.id).timeout(const Duration(seconds: 4));
    } catch (_) {
      // Offline: the copy on screen is the best there is.
    }
    if (!mounted) return;
    await _push(MaterialPageRoute(builder: (_) => EditDogScreen(dog: fresh)));
    _loadDogs();
  }

  Widget _dogCard(Dog dog, {bool tiled = false}) {
    final nag = !_isStaff && dog.needsCertificate;
    final detailsNag = !_isStaff && dog.needsDetails;
    Future<void> open() async {
      final result = await _push(
        MaterialPageRoute(
          builder: (_) => DogHomeScreen(dog: dog, isStaff: _isStaff),
        ),
      );
      if (result == 'deleted') {
        _refresh();
      } else {
        // The dog may have been edited on the profile
        // screen; reload so the list reflects the latest
        // server state (e.g. schedule type / days).
        _loadDogs();
      }
    }

    // A fixed 200dp banner in the list; fills the tile above the name in the
    // grid (height null = let the tile's constraints size it).
    Widget image({double? height}) => dog.profileImageUrl != null
        ? CachedNetworkImage(
            imageUrl: dog.profileImageUrl!,
            height: height,
            fit: BoxFit.cover,
            placeholder: (context, url) => Container(
              height: height,
              color: Colors.grey[200],
              child: const Center(child: CircularProgressIndicator()),
            ),
            errorWidget: (context, url, error) =>
                SizedBox(height: height, child: Center(child: Picon(PiconsDuotone.warningCircle))),
          )
        : Container(
            height: height,
            color: Colors.grey[200],
            child: Center(child: Picon(PiconsDuotone.pawPrint, size: 48, color: Colors.grey[400])),
          );

    if (tiled) {
      return Card(
        margin: EdgeInsets.zero,
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: open,
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Expanded(child: image()),
              Padding(
                padding: const EdgeInsets.all(12.0),
                child: Text(
                  dog.name,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: Theme.of(context).textTheme.titleLarge,
                ),
              ),
              if (nag) _certificateNag(dog, compact: true),
              if (detailsNag) _detailsNag(dog, compact: true),
            ],
          ),
        ),
      );
    }

    return Card(
      margin: const EdgeInsets.only(bottom: 16),
      child: InkWell(
        onTap: open,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            if (dog.profileImageUrl != null)
              ClipRRect(
                borderRadius: const BorderRadius.vertical(top: Radius.circular(14)),
                child: image(height: 200),
              ),
            Padding(
              padding: const EdgeInsets.all(16.0),
              child: Text(
                dog.name,
                style: Theme.of(context).textTheme.headlineSmall,
              ),
            ),
            if (nag && !detailsNag)
              ClipRRect(
                borderRadius: const BorderRadius.vertical(bottom: Radius.circular(14)),
                child: _certificateNag(dog),
              ),
            if (nag && detailsNag) _certificateNag(dog),
            if (detailsNag)
              ClipRRect(
                borderRadius: const BorderRadius.vertical(bottom: Radius.circular(14)),
                child: _detailsNag(dog),
              ),
          ],
        ),
      ),
    );
  }
}

