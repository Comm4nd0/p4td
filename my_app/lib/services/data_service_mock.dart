part of 'data_service.dart';

class MockDataService implements DataService {
  final _dogs = [
    Dog(
      id: '1',
      name: 'Buddy',
      ownerId: 'user1',
      profileImageUrl:
          'https://images.unsplash.com/photo-1552053831-71594a27632d?auto=format&fit=crop&w=500&q=60',
    ),
    Dog(
      id: '2',
      name: 'Bella',
      ownerId: 'user1',
      profileImageUrl:
          'https://images.unsplash.com/photo-1583511655857-d19b40a7a54e?auto=format&fit=crop&w=500&q=60',
    ),
  ];

  @override
  Future<List<Dog>> getDogs() async {
    await Future.delayed(const Duration(milliseconds: 500)); // Simulate network
    return _dogs;
  }

  @override
  Future<Dog> getDogById(String dogId) async {
    final index = _dogs.indexWhere((d) => d.id == dogId);
    if (index == -1) throw Exception('Dog not found');
    return _dogs[index];
  }

  @override
  CachedEntry<List<Dog>>? cachedDogs() =>
      (data: _dogs, cachedAt: DateTime.now());

  @override
  CachedEntry<Dog>? cachedDogById(String dogId) {
    final index = _dogs.indexWhere((d) => d.id == dogId);
    if (index == -1) return null;
    return (data: _dogs[index], cachedAt: DateTime.now());
  }

  @override
  CachedEntry<List<DailyDogAssignment>>? cachedTodayAssignments(
          DateTime date) =>
      null;

  @override
  Future<UserProfile> getProfile() async {
    return UserProfile(username: 'test', email: 'test@example.com');
  }

  @override
  Future<void> updateProfile(UserProfile profile) async {}

  @override
  Future<void> saveDashboardLayout(List<String> sectionIds) async {}

  @override
  Future<void> updateStaffColor(String hexColor) async {}

  @override
  Future<UserProfile> uploadProfilePhoto(
      Uint8List imageBytes, String imageName) async {
    return UserProfile(username: 'test', email: 'test@example.com');
  }

  @override
  Future<UserProfile> deleteProfilePhoto() async {
    return UserProfile(username: 'test', email: 'test@example.com');
  }

  @override
  Future<OwnerProfile> getOwnerProfile(int userId) async {
    return OwnerProfile(
      userId: userId,
      username: 'john_doe',
      email: 'john@example.com',
      address: '123 Main St',
      phoneNumber: '555-1234',
    );
  }

  @override
  Future<OwnerProfile> updateOwnerProfile(int userId,
      {String? address, String? phoneNumber}) async {
    return OwnerProfile(
      userId: userId,
      username: 'john_doe',
      email: 'john@example.com',
      address: address ?? '123 Main St',
      phoneNumber: phoneNumber ?? '555-1234',
    );
  }

  @override
  Future<Dog> updateDog(Dog dog,
      {String? name,
      String? foodInstructions,
      String? medicalNotes,
      String? registeredVet,
      String? contactNumber,
      String? emergencyContactNumber,
      String? address,
      String? postcode,
      String? accessInstructions,
      String? vanPlacement,
      String? generalNotes,
      Uint8List? imageBytes,
      String? imageName,
      bool deletePhoto = false,
      List<Weekday>? daysInDaycare,
      DropoffTime? preferredDropoffTime,
      ScheduleType? scheduleType,
      DateTime? fortnightlyStartDate,
      bool? ownerBringsDefault,
      bool? ownerCollectsDefault,
      TimeOfDay? ownerBringsDefaultTime,
      TimeOfDay? ownerCollectsDefaultTime,
      DogSex? sex,
      DateTime? dateOfBirth,
      bool? isSpayed,
      bool clearDateOfBirth = false,
      DateTime? lastVaccinationDate,
      bool clearLastVaccinationDate = false,
      DateTime? lastFleaTreatmentDate,
      bool clearLastFleaTreatmentDate = false,
      DateTime? lastWormTreatmentDate,
      bool clearLastWormTreatmentDate = false,
      Map<String, bool>? consents,
      String? enrichmentPlan,
      double? dailyRate,
      bool clearDailyRate = false,
      bool clearPreferredDropoffTime = false}) async {
    await Future.delayed(const Duration(milliseconds: 300)); // Simulate network
    final index = _dogs.indexWhere((d) => d.id == dog.id);
    if (index == -1) {
      throw Exception('Dog not found');
    }
    final updatedDog = _dogs[index].copyWith(
      name: name,
      foodInstructions: foodInstructions,
      medicalNotes: medicalNotes,
      registeredVet: registeredVet,
      contactNumber: contactNumber,
      emergencyContactNumber: emergencyContactNumber,
      address: address,
      accessInstructions: accessInstructions,
      vanPlacement: vanPlacement,
      generalNotes: generalNotes,
      daysInDaycare: daysInDaycare,
      scheduleType: scheduleType,
      fortnightlyStartDate: fortnightlyStartDate,
      clearFortnightlyStartDate: (scheduleType ?? _dogs[index].scheduleType) !=
          ScheduleType.fortnightly,
      profileImageUrl: deletePhoto ? null : _dogs[index].profileImageUrl,
      sex: sex,
      dateOfBirth: clearDateOfBirth ? null : dateOfBirth,
      isSpayed: isSpayed,
    );
    _dogs[index] = updatedDog;
    return updatedDog;
  }

  @override
  Future<Dog> createDog(
      {required String name,
      String? foodInstructions,
      String? medicalNotes,
      String? registeredVet,
      String? contactNumber,
      String? emergencyContactNumber,
      String? address,
      String? postcode,
      String? accessInstructions,
      String? vanPlacement,
      String? generalNotes,
      Uint8List? imageBytes,
      String? imageName,
      List<Weekday>? daysInDaycare,
      String? ownerId,
      DropoffTime? preferredDropoffTime,
      ScheduleType? scheduleType,
      DateTime? fortnightlyStartDate,
      bool? ownerBringsDefault,
      bool? ownerCollectsDefault,
      TimeOfDay? ownerBringsDefaultTime,
      TimeOfDay? ownerCollectsDefaultTime,
      DogSex? sex,
      DateTime? dateOfBirth,
      bool? isSpayed,
      DateTime? lastVaccinationDate,
      DateTime? lastFleaTreatmentDate,
      DateTime? lastWormTreatmentDate,
      Map<String, bool>? consents,
      String? enrichmentPlan}) async {
    return Dog(
      id: '99',
      name: name,
      ownerId: 'user1',
      registeredVet: registeredVet,
      contactNumber: contactNumber,
      emergencyContactNumber: emergencyContactNumber,
      address: address,
      accessInstructions: accessInstructions,
      vanPlacement: vanPlacement,
      generalNotes: generalNotes,
      ownerBringsDefault: ownerBringsDefault ?? false,
      ownerCollectsDefault: ownerCollectsDefault ?? false,
      ownerBringsDefaultTime: ownerBringsDefaultTime,
      ownerCollectsDefaultTime: ownerCollectsDefaultTime,
      sex: sex,
      dateOfBirth: dateOfBirth,
      scheduleType: scheduleType ?? ScheduleType.weekly,
      fortnightlyStartDate: fortnightlyStartDate,
      isSpayed: isSpayed ?? false,
    );
  }

  @override
  Future<List<PostcodeAddress>> lookupPostcode(String postcode) async =>
      const [];

  @override
  Future<DogHealthFlags> getDogHealthFlags() async =>
      const DogHealthFlags.empty();

  @override
  Future<void> deleteDog(String dogId) async {
    _dogs.removeWhere((d) => d.id == dogId);
  }

  @override
  Future<Dog> assignDogToUser(String dogId,
      {int? owner,
      List<int>? additionalOwners,
      bool removeOwner = false}) async {
    final index = _dogs.indexWhere((d) => d.id == dogId);
    if (index == -1) throw Exception('Dog not found');
    return _dogs[index];
  }

  @override
  Future<List<Photo>> getPhotos(String dogId) async {
    await Future.delayed(const Duration(milliseconds: 500));
    return [
      Photo(
        id: 'p1',
        dogId: dogId,
        url:
            'https://images.unsplash.com/photo-1548199973-03cce0bbc87b?auto=format&fit=crop&w=500&q=60',
        takenAt: DateTime.now().subtract(const Duration(days: 1)),
        comments: const [],
      ),
      Photo(
        id: 'p2',
        dogId: dogId,
        url:
            'https://images.unsplash.com/photo-1591769225440-811ad7d6eca6?auto=format&fit=crop&w=500&q=60',
        takenAt: DateTime.now().subtract(const Duration(days: 3)),
        comments: const [],
      ),
      Photo(
        id: 'p3',
        dogId: dogId,
        url:
            'https://images.unsplash.com/photo-1587300003388-59208cc962cb?auto=format&fit=crop&w=500&q=60',
        takenAt: DateTime.now().subtract(const Duration(days: 5)),
        comments: const [],
      ),
    ];
  }

  @override
  Future<Photo> uploadPhoto(
      String dogId, Uint8List imageBytes, String imageName, DateTime takenAt,
      {String? filePath}) async {
    await Future.delayed(const Duration(milliseconds: 300));
    return Photo(
      id: 'p_new',
      dogId: dogId,
      url:
          'https://images.unsplash.com/photo-1548199973-03cce0bbc87b?auto=format&fit=crop&w=500&q=60',
      takenAt: takenAt,
      comments: const [],
    );
  }

  @override
  Future<PhotoBatchResult> uploadMultiplePhotos(
    String dogId,
    List<(Uint8List, String, DateTime)> images, {
    void Function(int completed, int total)? onProgress,
  }) async {
    await Future.delayed(const Duration(milliseconds: 500));
    final photos = <Photo>[];
    for (int i = 0; i < images.length; i++) {
      photos.add(Photo(
        id: 'p_new_$i',
        dogId: dogId,
        url:
            'https://images.unsplash.com/photo-1548199973-03cce0bbc87b?auto=format&fit=crop&w=500&q=60',
        takenAt: images[i].$3,
        comments: const [],
      ));
      onProgress?.call(i + 1, images.length);
    }
    return (uploaded: photos, failures: const <UploadFailure>[]);
  }

  @override
  Future<List<DateChangeRequest>> getDateChangeRequests({String? dogId}) async {
    return [];
  }

  @override
  Future<void> updateDateChangeRequestStatus(
      String requestId, String status) async {
    // Mock implementation
  }

  @override
  Future<void> submitDateChangeRequest({
    required String dogId,
    required DateTime originalDate,
    DateTime? newDate,
  }) async {}

  @override
  Future<void> submitAdditionalDayRequest({
    required String dogId,
    required DateTime requestedDate,
  }) async {}

  @override
  Future<({List<DateTime> attended, List<DateTime> removed})>
      getDogPastAttendance(String dogId, {DateTime? from}) async =>
          (attended: <DateTime>[], removed: <DateTime>[]);
  @override
  Future<Map<DateTime, InvoiceCoverage>> getDogInvoiceCoverage(
          String dogId) async =>
      {};

  @override
  Future<List<gm.GroupMedia>> getFeed({String? dogId}) async => [];
  @override
  Future<gm.GroupMedia> getFeedItem(String mediaId) async =>
      throw UnimplementedError();
  @override
  Future<FeedPage> getFeedPage({String? dogId, int page = 1}) async =>
      const FeedPage(items: [], hasMore: false);
  @override
  Future<Map<String, int>> getFeedTodayStats() async => {};

  @override
  Future<void> uploadGroupMedia({
    required Uint8List fileBytes,
    required String fileName,
    required bool isVideo,
    String? caption,
    Uint8List? thumbnailBytes,
    List<String>? taggedDogIds,
    void Function(int sentBytes, int totalBytes)? onSendProgress,
    String? filePath,
  }) async {}

  @override
  Future<List<UploadFailure>> uploadMultipleGroupMedia({
    required List<(Uint8List, String)> files,
    String? caption,
    List<String?>? captionsByFile,
    List<List<String>>? taggedDogIdsByFile,
    void Function(int completed, int total)? onProgress,
    void Function(int index, int sentBytes, int totalBytes)? onFileProgress,
    List<String?>? filePathsByFile,
  }) async =>
      [];

  @override
  Future<void> deleteGroupMedia(String mediaId) async {}

  @override
  Future<gm.GroupMedia> updateGroupMedia(String mediaId,
      {String? caption, List<String>? taggedDogIds}) async {
    throw UnimplementedError();
  }

  @override
  Future<gm.GroupMedia> toggleReaction(String mediaId, String emoji) async {
    throw UnimplementedError();
  }

  @override
  Future<List<Map<String, dynamic>>> getReactionDetails(String mediaId) async {
    return [];
  }

  @override
  Future<List<BoardingRequest>> getBoardingRequests() async {
    return [];
  }

  @override
  Future<void> updateBoardingRequestStatus(int requestId, String status,
      {int? assignedStaffId}) async {}

  @override
  Future<void> assignBoardingStaff(int requestId, int? staffId) async {}

  @override
  Future<void> deleteBoardingRequest(int requestId) async {}

  @override
  Future<void> updateBoardingRequest(
    int requestId, {
    DateTime? startDate,
    DateTime? endDate,
    String? specialInstructions,
  }) async {}

  @override
  Future<void> requestBoardingChange(int requestId,
      {required DateTime startDate,
      required DateTime endDate,
      String? note}) async {}

  @override
  Future<void> withdrawBoardingChange(int requestId) async {}

  @override
  Future<void> reviewBoardingChange(int requestId,
      {required bool approve, String? reason}) async {}

  @override
  Future<void> createBoardingRequest({
    required List<int> dogIds,
    required DateTime startDate,
    required DateTime endDate,
    String? specialInstructions,
    int? ownerId,
  }) async {}

  @override
  Future<List<OwnerProfile>> getOwners() async {
    return [
      OwnerProfile(userId: 1, username: 'user1', email: 'user1@example.com'),
      OwnerProfile(userId: 2, username: 'user2', email: 'user2@example.com'),
    ];
  }

  @override
  Future<void> addComment(String mediaId, String text,
      {bool isProfilePhoto = false}) async {}

  @override
  Future<void> deleteComment(String commentId) async {}

  @override
  Future<void> registerDeviceToken(String token, String deviceType) async {}

  @override
  Future<void> deregisterDeviceToken(String token) async {}

  @override
  Future<List<DailyDogAssignment>> getMyAssignments({DateTime? date}) async =>
      [];

  @override
  Future<List<DailyDogAssignment>> getTodayAssignments(
          {DateTime? date}) async =>
      [];

  @override
  Future<List<CompatibilityConflict>> getCompatibilityConflicts(
          {DateTime? date}) async =>
      [];
  @override
  Future<void> acknowledgeCompatibilityConflict(
      {required DateTime date,
      required int dogAId,
      required int dogBId,
      List<int> dogIds = const []}) async {}

  @override
  Future<DayChanges> getDayChanges({DateTime? date}) async =>
      DayChanges(date: date ?? DateTime.now(), weekday: '', changes: const []);
  @override
  Future<DayChanges> acknowledgeDayChanges(
          {required DateTime date, List<DayChange>? changes}) async =>
      DayChanges(date: date, weekday: '', changes: const []);

  @override
  Future<PhotoTaggingStatus> getPhotoTagging({DateTime? date}) async =>
      const PhotoTaggingStatus(total: 0, tagged: 0, untagged: []);

  @override
  Future<List<DogBirthday>> getBirthdays({DateTime? date}) async => const [];

  @override
  Future<OwnerHandoverStatus> getOwnerHandovers({DateTime? date}) async =>
      const OwnerHandoverStatus(
        dropOff:
            OwnerHandoverLegStatus(leg: OwnerHandoverLeg.dropOff, count: 0),
        collection:
            OwnerHandoverLegStatus(leg: OwnerHandoverLeg.collection, count: 0),
      );

  @override
  Future<OwnerHandoverStatus> assignOwnerHandover({
    required DateTime date,
    required OwnerHandoverLeg leg,
    required int? staffMemberId,
  }) =>
      getOwnerHandovers(date: date);

  @override
  Future<List<Dog>> getUnassignedDogs({DateTime? date}) async => [];

  @override
  Future<AssignDogsResult> assignDogsToMe(List<int> dogIds,
          {DateTime? date}) async =>
      AssignDogsResult(created: []);

  @override
  Future<AssignDogsResult> assignDogs(List<int> dogIds, int staffMemberId,
          {DateTime? date}) async =>
      AssignDogsResult(created: []);

  @override
  Future<List<Map<String, dynamic>>> getStaffMembers() async => [];

  @override
  Future<DailyDogAssignment> updateAssignmentStatus(
      int assignmentId, AssignmentStatus status) async {
    throw UnimplementedError();
  }

  @override
  Future<DailyDogAssignment> setAssignmentTransport(
    int assignmentId, {
    required bool? ownerBrings,
    required bool? ownerCollects,
    required TimeOfDay? ownerBringsTime,
    required TimeOfDay? ownerCollectsTime,
    ({int? pickup, int? dropoff})? addresses,
  }) async {
    throw UnimplementedError();
  }

  @override
  Future<DailyDogAssignment> setAssignmentAddresses(int assignmentId,
      {required int? pickupAddressId, required int? dropoffAddressId}) async {
    throw UnimplementedError();
  }

  @override
  Future<DailyDogAssignment> reassignDog(
    int assignmentId,
    int newStaffMemberId, {
    AssignmentScope scope = AssignmentScope.justThisDay,
  }) async {
    throw UnimplementedError();
  }

  @override
  Future<BulkReassignResult> bulkReassignDogs(
    List<int> assignmentIds,
    int newStaffMemberId, {
    AssignmentScope scope = AssignmentScope.justThisDay,
  }) async =>
      BulkReassignResult(updated: const []);

  @override
  Future<void> unassignDog(
    int assignmentId, {
    AssignmentScope scope = AssignmentScope.justThisDay,
  }) async {}

  @override
  Future<void> removeDogFromDay(int dogId, DateTime date) async {}

  @override
  Future<Map<String, dynamic>> swapStaff({
    required int fromStaffId,
    required int toStaffId,
    required SwapScope scope,
    DateTime? date,
  }) async =>
      {'roster_rows_updated': 0, 'assignment_rows_updated': 0};

  @override
  Future<List<Map<String, dynamic>>> getWeekdayRoster(
          {int? weekday, int? staffMemberId}) async =>
      [];

  @override
  Future<Map<String, dynamic>> getSuggestedAssignments(
          {DateTime? date}) async =>
      {};

  @override
  Future<Map<String, dynamic>> autoAssign({DateTime? date}) async => {};

  @override
  Future<void> sendTrafficAlert(String alertType,
      {DateTime? date, String? detail, List<int>? dogIds}) async {}

  @override
  Future<void> reorderAssignments(List<int> assignmentIds) async {}

  @override
  Future<bool> isRoutePlanningEnabled() async => false;

  @override
  Future<RouteOptimisation> optimiseRoute(
          {required int staffMemberId, DateTime? date}) async =>
      RouteOptimisation(
          staffMemberId: staffMemberId,
          assignmentIds: const [],
          dogs: const [],
          currentMinutes: 0,
          optimisedMinutes: 0);

  @override
  Future<List<RoutePlanDriver>> getRoutePlanDrivers({DateTime? date}) async =>
      const [];

  @override
  Future<RoutePlan> planRoutes(
          {required Map<int, int?> drivers, DateTime? date}) async =>
      const RoutePlan(routes: []);

  @override
  Future<int> applyRoutePlan(
          {required Map<int, List<int>> routes, DateTime? date}) async =>
      0;

  @override
  Future<List<SupportQuery>> getSupportQueries() async => [];
  @override
  Future<SupportQuery> getSupportQuery(int queryId) async =>
      throw UnimplementedError();
  @override
  Future<SupportQuery> createSupportQuery(
          {required String subject, required String initialMessage}) async =>
      throw UnimplementedError();
  @override
  Future<SupportQuery> createStaffQuery(
          {required int ownerId,
          required String subject,
          required String initialMessage}) async =>
      throw UnimplementedError();
  @override
  Future<SupportQuery> addQueryMessage(int queryId, String text) async =>
      throw UnimplementedError();
  @override
  Future<SupportQuery> resolveQuery(int queryId) async =>
      throw UnimplementedError();
  @override
  Future<SupportQuery> reopenQuery(int queryId) async =>
      throw UnimplementedError();
  @override
  Future<void> markQueryRead(int queryId) async {}
  @override
  Future<int> getUnresolvedQueryCount() async => 0;

  // Contact Inquiries
  @override
  Future<List<ContactInquiry>> getContactInquiries() async => [];
  @override
  Future<ContactInquiry> markInquiryRead(int inquiryId) async =>
      throw UnimplementedError();
  @override
  Future<ContactInquiry> markInquiryUnread(int inquiryId) async =>
      throw UnimplementedError();
  @override
  Future<int> getUnreadInquiryCount() async => 0;
  @override
  Future<ContactInquiry> markInquiryReplied(int inquiryId) async =>
      throw UnimplementedError();
  @override
  Future<ContactInquiry> markInquiryUnreplied(int inquiryId) async =>
      throw UnimplementedError();
  @override
  Future<void> deleteInquiry(int inquiryId) async {}

  // Closure Days
  @override
  Future<List<ClosureDay>> getClosureDays(
          {DateTime? fromDate, DateTime? toDate}) async =>
      [];
  @override
  Future<List<RoadworkIssue>> getRoadworks({DateTime? date}) async => [];
  @override
  Future<ClosureDay> createClosureDay(
          {required DateTime date,
          required ClosureType closureType,
          String reason = '',
          int? capacityOverride}) async =>
      throw UnimplementedError();
  @override
  Future<void> deleteClosureDay(int id) async {}

  // Vaccinations
  @override
  Future<List<VaccinationRecord>> getVaccinations(String dogId) async => [];
  @override
  Future<VaccinationRecord> createVaccination(
          {required String dogId,
          required String name,
          required DateTime dateAdministered,
          required DateTime expiryDate,
          String? notes}) async =>
      throw UnimplementedError();
  @override
  Future<VaccinationRecord> updateVaccination(int id,
          {String? name,
          DateTime? dateAdministered,
          DateTime? expiryDate,
          String? notes}) async =>
      throw UnimplementedError();
  @override
  Future<void> deleteVaccination(int id) async {}

  @override
  Future<List<DogAddress>> getDogAddresses(String dogId) async => [];

  @override
  Future<DogAddress> saveDogAddress(
      {required String dogId,
      int? id,
      required String label,
      required String address,
      required String postcode,
      required String accessInstructions}) async {
    return DogAddress(
        id: id ?? 1,
        label: label,
        address: address,
        postcode: postcode,
        accessInstructions: accessInstructions,
        displayName: label.isEmpty ? address : label);
  }

  @override
  Future<void> deleteDogAddress(int id) async {}

  // Vaccination certificates
  @override
  Future<List<VaccinationCertificate>> getVaccinationCertificates(
          String dogId) async =>
      [];
  @override
  Future<int> sendCertificateReminder(String dogId) async => 1;

  @override
  Future<int> sendDetailsReminder(String dogId) async => 1;
  @override
  Future<VaccinationCertificate> uploadVaccinationCertificate(
          {required String dogId,
          required Uint8List bytes,
          required String filename,
          DateTime? vaccinationDate}) async =>
      throw UnimplementedError();
  @override
  Future<void> deleteVaccinationCertificate(int id) async {}
  @override
  Future<Uint8List> downloadVaccinationCertificate(int id) async =>
      throw UnimplementedError();

  // Owner calendar & waitlist
  @override
  Future<OwnerCalendar> getOwnerCalendar(
          {DateTime? start, DateTime? end}) async =>
      throw UnimplementedError();
  @override
  Future<CalendarFeedLink?> getCalendarFeedLink() async =>
      throw UnimplementedError();
  @override
  Future<CalendarFeedLink> createCalendarFeedLink() async =>
      throw UnimplementedError();
  @override
  Future<void> deleteCalendarFeedLink() async => throw UnimplementedError();
  @override
  Future<WaitlistEntry> joinWaitlist(
          {required String dogId, required DateTime date}) async =>
      throw UnimplementedError();
  @override
  Future<void> leaveWaitlist(int entryId) async {}

  // Dog Notes
  @override
  Future<List<DogNote>> getDogNotes({int? dogId, String? noteType}) async => [];
  @override
  Future<DogNote> createDogNote(
          {required int dogId,
          int? relatedDogId,
          List<int> extraDogIds = const [],
          required DogNoteType noteType,
          required String text,
          bool isPositive = true}) async =>
      throw UnimplementedError();
  @override
  Future<void> updateDogNote(int noteId,
      {String? text, bool? isPositive}) async {}
  @override
  Future<void> deleteDogNote(int noteId) async {}

  // Staff Availability
  @override
  Future<List<StaffAvailability>> getMyAvailability() async => [];
  @override
  Future<List<StaffAvailability>> setMyAvailability(
          List<Map<String, dynamic>> availability) async =>
      [];
  @override
  Future<List<StaffAvailability>> getStaffAvailability(int staffId) async => [];
  @override
  Future<List<StaffAvailability>> setStaffAvailability(
          int staffId, List<Map<String, dynamic>> availability) async =>
      [];
  @override
  Future<Map<String, dynamic>> getStaffCoverage() async => {};
  @override
  Future<List<Map<String, dynamic>>> getAvailableStaffForDate(
          DateTime date) async =>
      [];
  @override
  Future<Map<DateTime, List<String>>> getTeamTimeOff(
          {required DateTime start, required DateTime end}) async =>
      {};
  @override
  Future<List<DayOffRequest>> getMyDayOffRequests() async => [];
  @override
  Future<int> getPendingDayOffRequestCount() async => 0;
  @override
  Future<DayOffRequest> requestDayOff(
          {required DateTime date, String? reason, DateTime? rangeEnd}) async =>
      DayOffRequest(
          id: 1,
          staffMemberId: 1,
          staffMemberName: 'Test',
          date: date,
          createdAt: DateTime.now());
  @override
  Future<void> cancelDayOffRequest(int requestId) async {}
  @override
  Future<List<DayOffRequest>> getAllDayOffRequests() async => [];
  @override
  Future<DayOffRequest> approveDayOffRequest(int requestId) async =>
      DayOffRequest(
          id: requestId,
          staffMemberId: 1,
          staffMemberName: 'Test',
          date: DateTime.now(),
          status: DayOffStatus.approved,
          createdAt: DateTime.now());
  @override
  Future<DayOffRequest> denyDayOffRequest(int requestId) async => DayOffRequest(
      id: requestId,
      staffMemberId: 1,
      staffMemberName: 'Test',
      date: DateTime.now(),
      status: DayOffStatus.denied,
      createdAt: DateTime.now());

  // Booking Forms (intake requests)
  @override
  Future<List<IntakeRequest>> getIntakeRequests() async => [];
  @override
  Future<int> getPendingIntakeRequestCount() async => 0;
  @override
  Future<IntakeRequest> submitIntakeRequest(
          {String? phoneNumber,
          String? emergencyContactNumber,
          String? address,
          String? postcode,
          String? pickupInstructions,
          String? additionalInfo,
          required List<IntakeDog> dogs}) async =>
      IntakeRequest(id: 1, dogs: dogs, createdAt: DateTime.now());
  @override
  Future<IntakeRequest> uploadIntakeCertificate(
          {required int requestId,
          required int intakeDogId,
          required Uint8List bytes,
          required String filename,
          DateTime? vaccinationDate}) async =>
      IntakeRequest(id: requestId, createdAt: DateTime.now());
  @override
  Future<IntakeRequest> approveIntakeRequest(int requestId) async =>
      IntakeRequest(
          id: requestId,
          status: IntakeRequestStatus.approved,
          createdAt: DateTime.now());
  @override
  Future<IntakeRequest> denyIntakeRequest(int requestId,
          {String? reason}) async =>
      IntakeRequest(
          id: requestId,
          status: IntakeRequestStatus.denied,
          denialReason: reason,
          createdAt: DateTime.now());
  @override
  Future<void> deleteIntakeRequest(int requestId) async {}

  // Link my dog
  @override
  Future<List<DogLinkRequest>> getDogLinkRequests() async => [];
  @override
  Future<DogLinkRequest> submitDogLinkRequest(
          {required String dogName,
          String? postcode,
          String? phoneNumber,
          String? notes}) async =>
      DogLinkRequest(id: 1, dogName: dogName, createdAt: DateTime.now());
  @override
  Future<DogLinkRequest> approveDogLinkRequest(int requestId,
          {required int dogId}) async =>
      DogLinkRequest(
          id: requestId,
          dogName: '',
          status: IntakeRequestStatus.approved,
          linkedDogId: dogId,
          createdAt: DateTime.now());
  @override
  Future<DogLinkRequest> denyDogLinkRequest(int requestId,
          {String? reason}) async =>
      DogLinkRequest(
          id: requestId,
          dogName: '',
          status: IntakeRequestStatus.denied,
          denialReason: reason,
          createdAt: DateTime.now());
  @override
  Future<void> deleteDogLinkRequest(int requestId) async {}

  // Dog Profile Change Requests
  @override
  Future<List<DogProfileChangeRequest>> getDogProfileChangeRequests(
          {String? status}) async =>
      [];
  @override
  Future<DogProfileChangeRequest> approveDogProfileChange(
          int requestId) async =>
      DogProfileChangeRequest(
          id: requestId,
          dogId: 1,
          dogName: 'Test',
          requestedById: 1,
          requestedByName: 'Test',
          proposedChanges: {},
          status: 'APPROVED',
          createdAt: DateTime.now());
  @override
  Future<DogProfileChangeRequest> rejectDogProfileChange(int requestId) async =>
      DogProfileChangeRequest(
          id: requestId,
          dogId: 1,
          dogName: 'Test',
          requestedById: 1,
          requestedByName: 'Test',
          proposedChanges: {},
          status: 'REJECTED',
          createdAt: DateTime.now());
  @override
  Future<int> getPendingDogProfileChangeCount() async => 0;

  // Staff Permissions (superuser only)
  @override
  Future<List<StaffPermission>> listStaffPermissions() async => [];
  @override
  Future<StaffPermission> updateStaffPermissions(
          int userId, Map<String, bool> permissions) async =>
      StaffPermission(
          userId: userId, username: 'test', email: 'test@example.com');

  // Fleet
  @override
  Future<List<Vehicle>> getVehicles() async => [];
  @override
  Future<Vehicle> getVehicle(int id) async =>
      Vehicle(id: id, name: 'Test Van', registration: 'TE57 VAN');
  @override
  Future<Vehicle> createVehicle(
          {required String name,
          required String registration,
          String? make,
          String? model,
          String? notes,
          String? status,
          DateTime? motDueDate,
          DateTime? serviceDueDate,
          DateTime? taxDueDate,
          Uint8List? imageBytes,
          String? imageName}) async =>
      Vehicle(id: 1, name: name, registration: registration);
  @override
  Future<Vehicle> updateVehicle(int id,
          {String? name,
          String? registration,
          String? make,
          String? model,
          String? notes,
          String? status,
          DateTime? motDueDate,
          DateTime? serviceDueDate,
          DateTime? taxDueDate,
          String? maintenanceNotes,
          Uint8List? imageBytes,
          String? imageName}) async =>
      Vehicle(
          id: id,
          name: name ?? 'Test Van',
          registration: registration ?? 'TE57 VAN');
  @override
  Future<Vehicle> updateVehicleRouting(int id,
          {int? dogCapacity, int? usualDriverId}) async =>
      Vehicle(
          id: id,
          name: '',
          registration: '',
          dogCapacity: dogCapacity,
          usualDriverId: usualDriverId);

  @override
  Future<void> deleteVehicle(int id) async {}
  @override
  Future<List<VehicleMaintenanceRecord>> getVehicleHistory(
          int vehicleId) async =>
      [];
  @override
  Future<List<VehicleDefect>> getVehicleDefects(
          {int? vehicleId, String? status}) async =>
      [];
  @override
  Future<VehicleDefect> getVehicleDefect(int id) async => VehicleDefect(
      id: id,
      vehicleId: 1,
      vehicleName: 'Test Van',
      title: 'Test',
      createdAt: DateTime.now());
  @override
  Future<VehicleDefect> createVehicleDefect(
          {required int vehicleId,
          required String title,
          String? description,
          String? severity,
          List<(Uint8List, String)> images = const []}) async =>
      VehicleDefect(
          id: 1,
          vehicleId: vehicleId,
          vehicleName: 'Test Van',
          title: title,
          createdAt: DateTime.now());
  @override
  Future<VehicleDefect> addDefectImages(
          int defectId, List<(Uint8List, String)> images) async =>
      VehicleDefect(
          id: defectId,
          vehicleId: 1,
          vehicleName: 'Test Van',
          title: 'Test',
          createdAt: DateTime.now());
  @override
  Future<VehicleDefect> changeDefectStatus(int defectId, String status) async =>
      VehicleDefect(
          id: defectId,
          vehicleId: 1,
          vehicleName: 'Test Van',
          title: 'Test',
          status: status,
          createdAt: DateTime.now());
  @override
  Future<VehicleDefect> addVehicleDefectComment(
          int defectId, String text) async =>
      VehicleDefect(
          id: defectId,
          vehicleId: 1,
          vehicleName: 'Test Van',
          title: 'Test',
          createdAt: DateTime.now());
  @override
  Future<int> getUnresolvedVehicleDefectCount() async => 0;
  @override
  Future<List<FacilityDefect>> getFacilityDefects({String? status}) async => [];
  @override
  Future<FacilityDefect> getFacilityDefect(int id) async =>
      FacilityDefect(id: id, title: 'Test', createdAt: DateTime.now());
  @override
  Future<FacilityDefect> createFacilityDefect(
          {required String title,
          String? location,
          String? description,
          String? severity,
          List<(Uint8List, String)> images = const []}) async =>
      FacilityDefect(
          id: 1, title: title, location: location, createdAt: DateTime.now());
  @override
  Future<FacilityDefect> addFacilityDefectImages(
          int defectId, List<(Uint8List, String)> images) async =>
      FacilityDefect(id: defectId, title: 'Test', createdAt: DateTime.now());
  @override
  Future<FacilityDefect> changeFacilityDefectStatus(
          int defectId, String status) async =>
      FacilityDefect(
          id: defectId,
          title: 'Test',
          status: status,
          createdAt: DateTime.now());
  @override
  Future<FacilityDefect> addFacilityDefectComment(
          int defectId, String text) async =>
      FacilityDefect(id: defectId, title: 'Test', createdAt: DateTime.now());
  @override
  Future<int> getUnresolvedFacilityDefectCount() async => 0;
  @override
  Future<List<Incident>> getIncidents(
          {String? dogId, String? status, bool openOnly = false}) async =>
      [];
  @override
  Future<List<DogChangeLog>> getDogChangeLogs({
    String? dogId,
    int? limit,
    String? actorId,
    String? action,
    String? category,
    DateTime? from,
    DateTime? to,
  }) async =>
      [];
  @override
  Future<List<DogChangeActor>> getDogChangeLogActors() async => [];
  @override
  Future<Incident> getIncident(int id) async =>
      Incident(id: id, title: 'Test', occurredAt: DateTime.now());
  @override
  Future<Incident> createIncident({
    required String title,
    required String incidentType,
    required String severity,
    required DateTime occurredAt,
    required List<IncidentDogEntry> dogs,
    String? location,
    String? description,
    String? injuries,
    String? actionTaken,
    bool vetRequired = false,
    String? vetDetails,
    List<int> staffPresentIds = const [],
    List<(Uint8List, String)> media = const [],
  }) async =>
      Incident(id: 1, title: title, occurredAt: occurredAt);
  @override
  Future<Incident> addIncidentMedia(
          int incidentId, List<(Uint8List, String)> media) async =>
      Incident(id: incidentId, title: 'Test', occurredAt: DateTime.now());
  @override
  Future<Incident> changeIncidentStatus(int incidentId, String status,
          {String? resolutionNotes}) async =>
      Incident(
          id: incidentId,
          title: 'Test',
          status: status,
          occurredAt: DateTime.now());
  @override
  Future<Incident> addIncidentComment(int incidentId, String text) async =>
      Incident(id: incidentId, title: 'Test', occurredAt: DateTime.now());
  @override
  Future<Incident> setIncidentOwnerNotified(
          int incidentId, String dogId, bool notified) async =>
      Incident(id: incidentId, title: 'Test', occurredAt: DateTime.now());
  @override
  Future<int> getOpenIncidentCount() async => 0;
  @override
  Future<List<Invoice>> getInvoices(
          {int? year, int? month, String? status, int? customerId}) async =>
      [];
  @override
  Future<Invoice> getInvoice(int id) async => _mockInvoice(id);
  @override
  Future<InvoiceGenerationResult> generateInvoices(int year, int month,
          {int? customerId, int? dogId}) async =>
      (created: 0, skipped: 0, manual: 0, inXero: 0, invoiceIds: const <int>[]);
  @override
  Future<Invoice> sendInvoice(int id) async => _mockInvoice(id, status: 'SENT');
  @override
  Future<int> sendAllInvoices(int year, int month) async => 0;
  @override
  Future<Invoice> regenerateInvoice(int id) async => _mockInvoice(id);
  @override
  Future<Invoice> recordInvoicePayment(int id,
          {required double amount,
          required String method,
          DateTime? paymentDate,
          String? notes}) async =>
      _mockInvoice(id, status: 'PAID');
  @override
  Future<Invoice> voidInvoice(int id) async => _mockInvoice(id, status: 'VOID');
  @override
  Future<Invoice> addInvoiceLine(int id,
          {required String description, required double amount}) async =>
      _mockInvoice(id);
  @override
  Future<Invoice> removeInvoiceLine(int id, int lineId) async =>
      _mockInvoice(id);
  @override
  Future<Invoice> pushInvoiceToXero(int id) async =>
      _mockInvoice(id, status: 'SENT');
  @override
  Future<Map<String, dynamic>> syncXeroInvoices() async =>
      {'checked': 0, 'payments_imported': 0, 'paid': 0, 'errors': 0};
  @override
  Future<String> getInvoicePayUrl(int id) async => 'https://in.xero.com/mock';
  @override
  Future<InvoiceSummary> getInvoiceSummary({int? year, int? month}) async =>
      InvoiceSummary();

  @override
  Future<BillingSettings> getBillingSettings() async =>
      BillingSettings(dayCarePrice: 25, boardingPricePerNight: 30);
  @override
  Future<BillingSettings> updateBillingSettings(
          {double? dayCarePrice,
          double? boardingPricePerNight,
          double? ownerTransportDiscount,
          double? dayCarePrice1Day,
          double? dayCarePrice2To4Days,
          double? dayCarePrice5Days}) async =>
      BillingSettings(
          dayCarePrice: dayCarePrice ?? 25,
          dayCarePrice1Day: dayCarePrice1Day ?? 40,
          dayCarePrice2To4Days: dayCarePrice2To4Days ?? 35,
          dayCarePrice5Days: dayCarePrice5Days ?? 33,
          boardingPricePerNight: boardingPricePerNight ?? 30,
          ownerTransportDiscount: ownerTransportDiscount ?? 0);
  @override
  Future<List<CustomerRate>> getCustomerRates() async => [];
  @override
  Future<CustomerRate> updateCustomerRates(int userId,
          {required double? daycareRate,
          required double? boardingRate,
          String? billingMode}) async =>
      CustomerRate(
          userId: userId,
          username: 'owner',
          daycareRate: daycareRate,
          boardingRate: boardingRate,
          billingMode: billingMode ?? 'MANUAL');
  @override
  Future<XeroContactMatches> getXeroContactMatches() async =>
      XeroContactMatches(connected: false);
  @override
  Future<CustomerRate> pinXeroContact(int userId, String contactId) async =>
      CustomerRate(userId: userId, username: 'owner', xeroContactId: contactId);
  @override
  Future<List<XeroContact>> searchXeroContacts(String query) async => [];

  Invoice _mockInvoice(int id, {String status = 'DRAFT'}) => Invoice(
        id: id,
        customerId: 1,
        customerName: 'Test Owner',
        customerEmail: 'owner@example.com',
        periodYear: 2026,
        periodMonth: 6,
        periodLabel: 'June 2026',
        status: status,
        total: 100,
        amountPaid: status == 'PAID' ? 100 : 0,
        balance: status == 'PAID' ? 0 : 100,
      );

  // --- Staff management (HR) ---
  @override
  Future<List<TeamMemberOverview>> getStaffTeamOverview() async => [];
  @override
  Future<StaffHrRecord> getStaffHrRecord(int staffId) async =>
      StaffHrRecord(id: 1, userId: staffId, name: 'Staff');
  @override
  Future<StaffHrRecord> updateStaffHrRecord(
          int recordId, Map<String, dynamic> fields) async =>
      StaffHrRecord(id: recordId, userId: 1, name: 'Staff');
  @override
  Future<List<StaffPayRate>> getStaffPayRates(int staffId) async => [];
  @override
  Future<StaffPayRate> createStaffPayRate(Map<String, dynamic> fields) async =>
      StaffPayRate(
          id: 1,
          staffMemberId: 1,
          payType: 'HOURLY',
          rate: '12.50',
          effectiveFrom: DateTime.now());
  @override
  Future<void> deleteStaffPayRate(int id) async {}
  @override
  Future<List<StaffMeeting>> getStaffMeetings({int? staffId}) async => [];
  @override
  Future<StaffMeeting> createStaffMeeting(Map<String, dynamic> fields) async =>
      StaffMeeting(id: 1, title: 'Meeting', scheduledFor: DateTime.now());
  @override
  Future<StaffMeeting> updateStaffMeeting(
          int id, Map<String, dynamic> fields) async =>
      StaffMeeting(id: id, title: 'Meeting', scheduledFor: DateTime.now());
  @override
  Future<void> deleteStaffMeeting(int id) async {}
  @override
  Future<List<StaffAppraisal>> getStaffAppraisals({int? staffId}) async => [];
  @override
  Future<StaffAppraisal> createStaffAppraisal(
          Map<String, dynamic> fields) async =>
      StaffAppraisal(id: 1, staffMemberId: 1, appraisalDate: DateTime.now());
  @override
  Future<StaffAppraisal> updateStaffAppraisal(
          int id, Map<String, dynamic> fields) async =>
      StaffAppraisal(id: id, staffMemberId: 1, appraisalDate: DateTime.now());
  @override
  Future<StaffAppraisal> shareStaffAppraisal(int id) async => StaffAppraisal(
      id: id,
      staffMemberId: 1,
      appraisalDate: DateTime.now(),
      status: 'SHARED');
  @override
  Future<List<SicknessAbsence>> getSicknessAbsences({int? staffId}) async => [];
  @override
  Future<SicknessAbsence> createSicknessAbsence(
          Map<String, dynamic> fields) async =>
      SicknessAbsence(id: 1, staffMemberId: 1, startDate: DateTime.now());
  @override
  Future<SicknessAbsence> updateSicknessAbsence(
          int id, Map<String, dynamic> fields) async =>
      SicknessAbsence(id: id, staffMemberId: 1, startDate: DateTime.now());
  @override
  Future<void> deleteSicknessAbsence(int id) async {}
  @override
  Future<List<StaffTrainingRecord>> getStaffTrainingRecords(
          {int? staffId}) async =>
      [];
  @override
  Future<StaffTrainingRecord> createStaffTrainingRecord(
          Map<String, dynamic> fields) async =>
      StaffTrainingRecord(id: 1, staffMemberId: 1, name: 'Canine First Aid');
  @override
  Future<void> deleteStaffTrainingRecord(int id) async {}
  @override
  Future<List<StaffCertification>> getStaffCertifications(
          {int? staffId}) async =>
      [];
  @override
  Future<StaffCertification> createStaffCertification(
          Map<String, dynamic> fields) async =>
      StaffCertification(id: 1, staffMemberId: 1);
  @override
  Future<StaffCertification> updateStaffCertification(
          int id, Map<String, dynamic> fields) async =>
      StaffCertification(id: id, staffMemberId: 1);
  @override
  Future<void> deleteStaffCertification(int id) async {}

  // --- Safety & compliance register ---
  @override
  Future<List<ComplianceCheck>> getComplianceChecks(
          {bool includeInactive = false}) async =>
      [];
  @override
  Future<ComplianceCheck> createComplianceCheck(
          Map<String, dynamic> fields) async =>
      ComplianceCheck(id: 1, name: 'Fire alarm test');
  @override
  Future<ComplianceCheck> updateComplianceCheck(
          int id, Map<String, dynamic> fields) async =>
      ComplianceCheck(id: id, name: 'Fire alarm test');
  @override
  Future<List<ComplianceLog>> getComplianceLogs(int checkTypeId) async => [];
  @override
  Future<ComplianceLog> logComplianceCheck(Map<String, dynamic> fields) async =>
      ComplianceLog(id: 1, checkTypeId: 1, performedOn: DateTime.now());
}
