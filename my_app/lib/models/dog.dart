import 'consents.dart';
import 'package:flutter/material.dart' show TimeOfDay;
import 'dog_address.dart';

enum Weekday {
  monday,
  tuesday,
  wednesday,
  thursday,
  friday,
  // Note: saturday and sunday removed - daycare only operates Mon-Fri
}

enum DogSex { male, female }

DogSex? parseDogSex(dynamic value) {
  if (value == null) return null;
  switch (value.toString().toUpperCase()) {
    case 'M':
      return DogSex.male;
    case 'F':
      return DogSex.female;
    default:
      return null;
  }
}

String? dogSexToApi(DogSex? sex) {
  switch (sex) {
    case DogSex.male:
      return 'M';
    case DogSex.female:
      return 'F';
    case null:
      return null;
  }
}

DateTime? parseApiDate(dynamic value) {
  if (value == null) return null;
  final s = value.toString();
  if (s.isEmpty) return null;
  return DateTime.tryParse(s);
}

String? formatApiDate(DateTime? d) {
  if (d == null) return null;
  return '${d.year.toString().padLeft(4, '0')}-${d.month.toString().padLeft(2, '0')}-${d.day.toString().padLeft(2, '0')}';
}

/// Parse a backend list of date strings (e.g. "2026-06-22") to DateTimes,
/// skipping any null/unparseable entries.
List<DateTime> parseApiDateList(dynamic value) {
  if (value is! List) return const [];
  final result = <DateTime>[];
  for (final item in value) {
    final d = parseApiDate(item);
    if (d != null) result.add(d);
  }
  return result;
}

/// Parse a backend numeric value (int, double, or numeric string) to a double.
double? parseApiDouble(dynamic value) {
  if (value == null) return null;
  if (value is num) return value.toDouble();
  return double.tryParse(value.toString());
}

/// Parse a backend time string ("HH:MM:SS" or "HH:MM") to TimeOfDay.
TimeOfDay? parseApiTime(dynamic value) {
  if (value == null) return null;
  final parts = value.toString().split(':');
  if (parts.length < 2) return null;
  final h = int.tryParse(parts[0]);
  final m = int.tryParse(parts[1]);
  if (h == null || m == null) return null;
  return TimeOfDay(hour: h, minute: m);
}

/// Format a TimeOfDay as "HH:MM" for API submission.
String formatApiTime(TimeOfDay t) =>
    '${t.hour.toString().padLeft(2, '0')}:${t.minute.toString().padLeft(2, '0')}';

extension WeekdayExtension on Weekday {
  String get displayName {
    return name[0].toUpperCase() + name.substring(1);
  }

  int get dayNumber {
    return index + 1; // Monday = 1, ..., Sunday = 7
  }
}

class OwnerDetails {
  final int userId;
  final String username;
  final String email;
  final String? firstName;
  final String? lastName;
  final String? phoneNumber;

  OwnerDetails({
    required this.userId,
    required this.username,
    required this.email,
    this.firstName,
    this.lastName,
    this.phoneNumber,
  });

  /// What staff know the person as: "First Last" (or whichever half we
  /// have), else the username — which for app sign-ups is their email.
  String get displayName {
    final name = '${firstName ?? ''} ${lastName ?? ''}'.trim();
    return name.isNotEmpty ? name : username;
  }

  /// True when [query] (already lower-cased) appears in the name, username
  /// or email, so a staff search finds "sue penney" and "sue@" alike.
  bool matches(String query) =>
      '$displayName $username $email'.toLowerCase().contains(query);

  factory OwnerDetails.fromJson(Map<String, dynamic> json) {
    return OwnerDetails(
      userId: json['user_id'] ?? 0,
      username: json['username'] ?? '',
      email: json['email'] ?? '',
      firstName: json['first_name'],
      lastName: json['last_name'],
      phoneNumber: json['phone_number'],
    );
  }
}

enum DropoffTime {
  after1530,
  after1600,
}

extension DropoffTimeExtension on DropoffTime {
  String get displayName {
    switch (this) {
      case DropoffTime.after1530:
        return 'After 15:30';
      case DropoffTime.after1600:
        return 'After 16:00';
    }
  }

  String get apiValue {
    switch (this) {
      case DropoffTime.after1530:
        return 'after_1530';
      case DropoffTime.after1600:
        return 'after_1600';
    }
  }

  static DropoffTime? fromApiValue(String? value) {
    switch (value) {
      case 'after_1530':
        return DropoffTime.after1530;
      case 'after_1600':
        return DropoffTime.after1600;
      default:
        return null;
    }
  }
}

enum ScheduleType {
  weekly,
  fortnightly,
  adHoc,
}

extension ScheduleTypeExtension on ScheduleType {
  String get displayName {
    switch (this) {
      case ScheduleType.weekly:
        return 'Weekly';
      case ScheduleType.fortnightly:
        return 'Fortnightly';
      case ScheduleType.adHoc:
        return 'Ad Hoc';
    }
  }

  String get apiValue {
    switch (this) {
      case ScheduleType.weekly:
        return 'weekly';
      case ScheduleType.fortnightly:
        return 'fortnightly';
      case ScheduleType.adHoc:
        return 'ad_hoc';
    }
  }

  static ScheduleType fromApiValue(String? value) {
    switch (value) {
      case 'fortnightly':
        return ScheduleType.fortnightly;
      case 'ad_hoc':
        return ScheduleType.adHoc;
      default:
        return ScheduleType.weekly;
    }
  }
}

class Dog {
  final String id;
  final String name;
  final String ownerId;
  final String? profileImageUrl;
  final String? foodInstructions;
  final String? medicalNotes;
  final String? registeredVet;

  /// Day-to-day contact number for this dog's household.
  final String? contactNumber;

  /// Emergency contact if the main number doesn't answer (may include a name).
  final String? emergencyContactNumber;
  final String? address;

  /// UK postcode of the pickup address; drives placement on the staff map.
  final String? postcode;
  final String? accessInstructions;

  /// Up to [DogAddress.maxPerDog] other places the dog can be collected from
  /// or taken home to on a given day; [address] stays the default.
  final List<DogAddress> alternativeAddresses;
  final String? vanPlacement;
  final String? generalNotes;

  /// Cached pickup coordinates (geocoded server-side from [postcode]/[address]). Null when
  /// the dog has no address or couldn't be geocoded — shown at base on the map.
  final double? latitude;
  final double? longitude;
  final List<Weekday> daysInDaycare;

  /// Day numbers the server holds for this dog that [Weekday] has no value
  /// for — 6 and 7, Saturday and Sunday. The API accepts 1–7 and the app only
  /// offers Monday to Friday, so these can't be shown or edited here, but they
  /// must survive a save: [daycareDayNumbers] puts them back. They used to be
  /// read as Monday, and the next save then wrote that Monday to the server.
  final List<int> otherDaycareDayNumbers;
  final OwnerDetails? ownerDetails;
  final List<OwnerDetails> additionalOwners;
  final DropoffTime? preferredDropoffTime;
  final ScheduleType scheduleType;
  final DateTime? fortnightlyStartDate;
  final bool ownerBringsDefault;
  final bool ownerCollectsDefault;
  final TimeOfDay? ownerBringsDefaultTime;
  final TimeOfDay? ownerCollectsDefaultTime;
  final DogSex? sex;
  final DateTime? dateOfBirth;

  /// When the dog was last vaccinated (auto-advanced by vaccination records).
  final DateTime? lastVaccinationDate;

  /// Server-computed: last vaccination was more than a year ago.
  final bool vaccinationOverdue;

  /// Server-computed (`certificate_status`): whether the vet's certificate on
  /// file evidences a vaccination within the last year — 'MISSING', 'EXPIRED'
  /// or 'OK'. Defaults to OK so an older server never makes the app nag.
  final String certificateStatus;

  /// Since when a certificate has been needed; null when [certificateStatus]
  /// is OK.
  final DateTime? certificateNeededSince;

  /// Server-computed (`missing_details`): the licence details from the
  /// booking form the owner still owes — keys of [licenceDetailLabels]. A
  /// detail sent in a profile change staff haven't decided is not owed; it
  /// is in [detailsAwaitingApproval] instead. Empty from an older server, so
  /// it never makes the app nag.
  final List<String> missingDetails;
  final List<String> detailsAwaitingApproval;

  /// When the dog was last treated for fleas / wormed, as the owner gave it.
  final DateTime? lastFleaTreatmentDate;
  final DateTime? lastWormTreatmentDate;

  /// The owner's answers to the licence consents (`models/consents.dart`):
  /// key → yes/no, a missing key unanswered.
  final Map<String, bool> consents;

  /// Licence condition 7.1: the enrichment programme agreed with the owner.
  final String? enrichmentPlan;
  final bool isSpayed;

  /// Payment-manager override of the per-day daycare rate. Null = the
  /// standard tier for how many days a week the dog is booked in.
  final double? dailyRate;

  /// Upcoming dates staff have removed the dog from (server-side REMOVED
  /// assignments with no matching cancellation request). The profile drops
  /// these from the dog's upcoming booked dates so it matches the dashboard.
  final List<DateTime> cancelledDates;

  /// Upcoming dates the dog is on the day's board (any non-REMOVED
  /// assignment). Assigning a dog to a staff member books it in exactly like
  /// an extra day, so the profile adds these to the dog's booked dates.
  final List<DateTime> assignedDates;

  Dog({
    required this.id,
    required this.name,
    required this.ownerId,
    this.profileImageUrl,
    this.foodInstructions,
    this.medicalNotes,
    this.registeredVet,
    this.contactNumber,
    this.emergencyContactNumber,
    this.address,
    this.postcode,
    this.accessInstructions,
    this.alternativeAddresses = const [],
    this.vanPlacement,
    this.generalNotes,
    this.latitude,
    this.longitude,
    this.daysInDaycare = const [],
    this.otherDaycareDayNumbers = const [],
    this.ownerDetails,
    this.additionalOwners = const [],
    this.preferredDropoffTime,
    this.scheduleType = ScheduleType.weekly,
    this.fortnightlyStartDate,
    this.ownerBringsDefault = false,
    this.ownerCollectsDefault = false,
    this.ownerBringsDefaultTime,
    this.ownerCollectsDefaultTime,
    this.sex,
    this.dateOfBirth,
    this.lastVaccinationDate,
    this.vaccinationOverdue = false,
    this.certificateStatus = 'OK',
    this.certificateNeededSince,
    this.missingDetails = const [],
    this.detailsAwaitingApproval = const [],
    this.lastFleaTreatmentDate,
    this.lastWormTreatmentDate,
    this.consents = const {},
    this.enrichmentPlan,
    this.isSpayed = false,
    this.dailyRate,
    this.cancelledDates = const [],
    this.assignedDates = const [],
  });

  /// Reads a `daycare_days` list as the API sends it: [weekdays] for Monday to
  /// Friday, [others] for any other day number the server accepts (6, 7).
  /// Anything that isn't a day number at all is ignored.
  static ({List<Weekday> weekdays, List<int> others}) parseDaycareDays(
      dynamic value) {
    final weekdays = <Weekday>[];
    final others = <int>[];
    if (value is List) {
      for (final item in value) {
        final n = item is num ? item.toInt() : int.tryParse(item.toString());
        if (n == null || n < 1 || n > 7) continue;
        if (n <= Weekday.values.length) {
          final day = Weekday.values[n - 1];
          if (!weekdays.contains(day)) weekdays.add(day);
        } else if (!others.contains(n)) {
          others.add(n);
        }
      }
    }
    return (weekdays: weekdays, others: others);
  }

  /// The `daycare_days` value to send for [days]: their numbers plus the
  /// weekend days this dog already had, in order.
  List<int> daycareDayNumbers(Iterable<Weekday> days) =>
      {...days.map((d) => d.dayNumber), ...otherDaycareDayNumbers}.toList()
        ..sort();

  /// A dog as every dog endpoint serves it — the list, the detail, and the
  /// reply to a create, an update or an owner change. One parser for all of
  /// them: there used to be five hand-copied ones and each write handed back
  /// a dog missing different fields.
  ///
  /// Every field but `id` may be missing or null (staff-only fields are
  /// stripped for owners, and older servers predate the newer ones).
  factory Dog.fromJson(Map<String, dynamic> json) {
    final days = parseDaycareDays(json['daycare_days']);
    final ownerDetails = json['owner_details'];
    final additionalOwners = json['additional_owners_details'];
    return Dog(
      id: json['id'].toString(),
      name: json['name']?.toString() ?? '',
      ownerId: (json['owner'] ?? '').toString(),
      profileImageUrl: json['profile_image'],
      foodInstructions: json['food_instructions'],
      medicalNotes: json['medical_notes'],
      registeredVet: json['registered_vet'],
      contactNumber: json['contact_number'],
      emergencyContactNumber: json['emergency_contact_number'],
      address: json['address'],
      postcode: json['postcode'],
      accessInstructions: json['access_instructions'],
      alternativeAddresses:
          DogAddress.listFromJson(json['alternative_addresses']),
      vanPlacement: json['van_placement'],
      generalNotes: json['general_notes'],
      latitude: parseApiDouble(json['latitude']),
      longitude: parseApiDouble(json['longitude']),
      daysInDaycare: days.weekdays,
      otherDaycareDayNumbers: days.others,
      ownerDetails: ownerDetails is Map
          ? OwnerDetails.fromJson(Map<String, dynamic>.from(ownerDetails))
          : null,
      additionalOwners: additionalOwners is List
          ? additionalOwners
              .whereType<Map>()
              .map((o) => OwnerDetails.fromJson(Map<String, dynamic>.from(o)))
              .toList()
          : const [],
      preferredDropoffTime:
          DropoffTimeExtension.fromApiValue(json['preferred_dropoff_time']),
      scheduleType: ScheduleTypeExtension.fromApiValue(json['schedule_type']),
      fortnightlyStartDate: parseApiDate(json['fortnightly_start_date']),
      ownerBringsDefault: json['owner_brings_default'] ?? false,
      ownerCollectsDefault: json['owner_collects_default'] ?? false,
      ownerBringsDefaultTime: parseApiTime(json['owner_brings_default_time']),
      ownerCollectsDefaultTime:
          parseApiTime(json['owner_collects_default_time']),
      sex: parseDogSex(json['sex']),
      dateOfBirth: parseApiDate(json['date_of_birth']),
      lastVaccinationDate: parseApiDate(json['last_vaccination_date']),
      vaccinationOverdue: json['vaccination_overdue'] ?? false,
      certificateStatus: json['certificate_status']?.toString() ?? 'OK',
      certificateNeededSince: parseApiDate(json['certificate_needed_since']),
      missingDetails: _stringList(json['missing_details']),
      detailsAwaitingApproval: _stringList(json['details_awaiting_approval']),
      lastFleaTreatmentDate: parseApiDate(json['last_flea_treatment_date']),
      lastWormTreatmentDate: parseApiDate(json['last_worm_treatment_date']),
      consents: parseConsents(json['consents']),
      enrichmentPlan: json['enrichment_plan'],
      isSpayed: json['is_spayed'] ?? false,
      dailyRate: double.tryParse(json['daily_rate']?.toString() ?? ''),
      cancelledDates: parseApiDateList(json['cancelled_dates']),
      assignedDates: parseApiDateList(json['assigned_dates']),
    );
  }

  /// The owner needs to attach a vaccination certificate: none on file, or
  /// the newest is over a year old. Everything that nags reads this.
  bool get needsCertificate => certificateStatus != 'OK';

  /// A certificate is on file but over a year old.
  bool get certificateExpired => certificateStatus == 'EXPIRED';

  /// The owner still owes licence details ([missingDetails]). Everything
  /// that nags about them reads this.
  bool get needsDetails => missingDetails.isNotEmpty;

  static List<String> _stringList(Object? json) =>
      json is List ? [for (final v in json) v.toString()] : const [];

  /// All owners (primary + additional) for convenience
  List<OwnerDetails> get allOwners {
    final owners = <OwnerDetails>[];
    if (ownerDetails != null) owners.add(ownerDetails!);
    owners.addAll(additionalOwners);
    return owners;
  }

  /// True when staff need to chase the owner about spay status:
  /// male, over 1 year old, and not marked spayed.
  bool get needsSpayPrompt {
    if (sex != DogSex.male || isSpayed || dateOfBirth == null) return false;
    return DateTime.now().difference(dateOfBirth!).inDays > 365;
  }

  Dog copyWith({
    String? id,
    String? name,
    String? ownerId,
    String? profileImageUrl,
    String? foodInstructions,
    String? medicalNotes,
    String? registeredVet,
    String? contactNumber,
    String? emergencyContactNumber,
    String? address,
    String? postcode,
    String? accessInstructions,
    List<DogAddress>? alternativeAddresses,
    String? vanPlacement,
    String? generalNotes,
    double? latitude,
    double? longitude,
    List<Weekday>? daysInDaycare,
    List<int>? otherDaycareDayNumbers,
    OwnerDetails? ownerDetails,
    List<OwnerDetails>? additionalOwners,
    DropoffTime? preferredDropoffTime,
    ScheduleType? scheduleType,
    DateTime? fortnightlyStartDate,
    bool clearFortnightlyStartDate = false,
    bool? ownerBringsDefault,
    bool? ownerCollectsDefault,
    TimeOfDay? ownerBringsDefaultTime,
    TimeOfDay? ownerCollectsDefaultTime,
    DogSex? sex,
    DateTime? dateOfBirth,
    DateTime? lastVaccinationDate,
    bool? vaccinationOverdue,
    String? certificateStatus,
    DateTime? certificateNeededSince,
    List<String>? missingDetails,
    List<String>? detailsAwaitingApproval,
    DateTime? lastFleaTreatmentDate,
    DateTime? lastWormTreatmentDate,
    Map<String, bool>? consents,
    String? enrichmentPlan,
    bool? isSpayed,
    double? dailyRate,
    List<DateTime>? cancelledDates,
    List<DateTime>? assignedDates,
  }) {
    return Dog(
      id: id ?? this.id,
      name: name ?? this.name,
      ownerId: ownerId ?? this.ownerId,
      profileImageUrl: profileImageUrl ?? this.profileImageUrl,
      foodInstructions: foodInstructions ?? this.foodInstructions,
      medicalNotes: medicalNotes ?? this.medicalNotes,
      registeredVet: registeredVet ?? this.registeredVet,
      contactNumber: contactNumber ?? this.contactNumber,
      emergencyContactNumber:
          emergencyContactNumber ?? this.emergencyContactNumber,
      address: address ?? this.address,
      postcode: postcode ?? this.postcode,
      accessInstructions: accessInstructions ?? this.accessInstructions,
      alternativeAddresses: alternativeAddresses ?? this.alternativeAddresses,
      vanPlacement: vanPlacement ?? this.vanPlacement,
      generalNotes: generalNotes ?? this.generalNotes,
      latitude: latitude ?? this.latitude,
      longitude: longitude ?? this.longitude,
      daysInDaycare: daysInDaycare ?? this.daysInDaycare,
      otherDaycareDayNumbers:
          otherDaycareDayNumbers ?? this.otherDaycareDayNumbers,
      ownerDetails: ownerDetails ?? this.ownerDetails,
      additionalOwners: additionalOwners ?? this.additionalOwners,
      preferredDropoffTime: preferredDropoffTime ?? this.preferredDropoffTime,
      scheduleType: scheduleType ?? this.scheduleType,
      fortnightlyStartDate: clearFortnightlyStartDate
          ? null
          : fortnightlyStartDate ?? this.fortnightlyStartDate,
      ownerBringsDefault: ownerBringsDefault ?? this.ownerBringsDefault,
      ownerCollectsDefault: ownerCollectsDefault ?? this.ownerCollectsDefault,
      ownerBringsDefaultTime:
          ownerBringsDefaultTime ?? this.ownerBringsDefaultTime,
      ownerCollectsDefaultTime:
          ownerCollectsDefaultTime ?? this.ownerCollectsDefaultTime,
      sex: sex ?? this.sex,
      dateOfBirth: dateOfBirth ?? this.dateOfBirth,
      lastVaccinationDate: lastVaccinationDate ?? this.lastVaccinationDate,
      vaccinationOverdue: vaccinationOverdue ?? this.vaccinationOverdue,
      certificateStatus: certificateStatus ?? this.certificateStatus,
      certificateNeededSince:
          certificateNeededSince ?? this.certificateNeededSince,
      missingDetails: missingDetails ?? this.missingDetails,
      detailsAwaitingApproval:
          detailsAwaitingApproval ?? this.detailsAwaitingApproval,
      lastFleaTreatmentDate:
          lastFleaTreatmentDate ?? this.lastFleaTreatmentDate,
      lastWormTreatmentDate:
          lastWormTreatmentDate ?? this.lastWormTreatmentDate,
      consents: consents ?? this.consents,
      enrichmentPlan: enrichmentPlan ?? this.enrichmentPlan,
      isSpayed: isSpayed ?? this.isSpayed,
      dailyRate: dailyRate ?? this.dailyRate,
      cancelledDates: cancelledDates ?? this.cancelledDates,
      assignedDates: assignedDates ?? this.assignedDates,
    );
  }
}
