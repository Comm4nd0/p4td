import 'dart:async';
import 'package:flutter/material.dart';
import 'package:picons/picons.dart';
import '../constants/app_colors.dart';
import '../models/dog.dart';
import '../models/intake_request.dart';
import '../services/data_service.dart';
import '../services/cache_service.dart';
import '../services/service_locator.dart';
import '../widgets/dog_health_fields.dart';
import '../widgets/fortnightly_start_week_field.dart';
import '../widgets/postcode_lookup_dialog.dart';
import '../widgets/page_body.dart';
import '../widgets/vaccination_certificate_picker.dart';
import 'link_dog_screen.dart';
import '../widgets/form_scroll_body.dart';

/// Per-dog form state on the booking form. Controllers live for the lifetime
/// of the screen and are disposed with it.
class _DogEntry {
  final nameController = TextEditingController();
  final foodController = TextEditingController();
  final medicalController = TextEditingController();
  final vetController = TextEditingController();
  final enrichmentController = TextEditingController();
  DogSex? sex;
  DateTime? dateOfBirth;
  bool isSpayed = false;
  ScheduleType scheduleType = ScheduleType.weekly;
  DateTime? fortnightlyStartDate;
  final Set<Weekday> days = {};

  /// The vet's certificate, required before the form can be submitted. The
  /// form itself is JSON, so the file is uploaded right after it, per dog;
  /// [serverId] and [certificateUploaded] let a failed upload be retried
  /// without submitting the form twice.
  PickedCertificate? certificate;

  /// File bytes aren't written to the local form draft. After restoring a
  /// draft, this flag tells the owner to pick that certificate again.
  bool certificateNeedsReattach = false;
  DateTime? lastVaccinationDate;
  DateTime? lastFleaTreatmentDate;
  DateTime? lastWormTreatmentDate;
  Map<String, bool> consents = {};
  int? serverId;
  bool certificateUploaded = false;

  void dispose() {
    nameController.dispose();
    foodController.dispose();
    medicalController.dispose();
    vetController.dispose();
    enrichmentController.dispose();
  }

  IntakeDog toIntakeDog() {
    return IntakeDog(
      name: nameController.text.trim(),
      sex: sex,
      dateOfBirth: dateOfBirth,
      isSpayed: isSpayed,
      foodInstructions: foodController.text.trim(),
      medicalNotes: medicalController.text.trim(),
      registeredVet: vetController.text.trim(),
      daysInDaycare: days.toList()..sort((a, b) => a.index.compareTo(b.index)),
      scheduleType: scheduleType,
      fortnightlyStartDate: fortnightlyStartDate,
      lastVaccinationDate: lastVaccinationDate,
      lastFleaTreatmentDate: lastFleaTreatmentDate,
      lastWormTreatmentDate: lastWormTreatmentDate,
      consents: consents,
      enrichmentPlan: enrichmentController.text.trim(),
    );
  }
}

/// The booking form: the second step after creating an account. Captures the
/// owner's contact details and everything staff need to intake their dog(s).
/// Submitting creates a pending request that staff approve or deny.
class BookingFormScreen extends StatefulWidget {
  const BookingFormScreen({super.key});

  @override
  State<BookingFormScreen> createState() => _BookingFormScreenState();
}

class _BookingFormScreenState extends State<BookingFormScreen> {
  final _formKey = GlobalKey<FormState>();
  final DataService _dataService = getIt<DataService>();
  final CacheService _cacheService = getIt<CacheService>();
  late final int _draftSession;

  bool _isSubmitting = false;
  bool _postcodeLookupEnabled = false;

  /// Set once the form itself is on the server; a retry after a failed
  /// certificate upload then only uploads what is still missing.
  int? _submittedRequestId;
  Timer? _draftSaveTimer;
  bool _restoringDraft = false;
  bool _draftRestored = false;
  bool _clearDraftOnDispose = false;

  final _phoneController = TextEditingController();
  final _emergencyContactController = TextEditingController();
  final _addressController = TextEditingController();
  final _postcodeController = TextEditingController();
  final _pickupController = TextEditingController();
  final _additionalInfoController = TextEditingController();

  final List<_DogEntry> _dogs = [_DogEntry()];

  @override
  void initState() {
    super.initState();
    _draftSession = _cacheService.session;
    for (final controller in _ownerControllers) {
      controller.addListener(_scheduleDraftSave);
    }
    _restoreDraft();
    for (final dog in _dogs) {
      _watchDogDraft(dog);
    }
    _prefillFromProfile();
  }

  List<TextEditingController> get _ownerControllers => [
        _phoneController,
        _emergencyContactController,
        _addressController,
        _postcodeController,
        _pickupController,
        _additionalInfoController,
      ];

  @override
  void dispose() {
    _draftSaveTimer?.cancel();
    if (!_clearDraftOnDispose) unawaited(_saveDraft(force: true));
    for (final controller in _ownerControllers) {
      controller.removeListener(_scheduleDraftSave);
    }
    _phoneController.dispose();
    _emergencyContactController.dispose();
    _addressController.dispose();
    _postcodeController.dispose();
    _pickupController.dispose();
    _additionalInfoController.dispose();
    for (final dog in _dogs) {
      dog.dispose();
    }
    super.dispose();
  }

  bool get _requestAlreadySaved => _submittedRequestId != null;
  bool get _intakeFieldsLocked => _requestAlreadySaved || _isSubmitting;

  void _watchDogDraft(_DogEntry dog) {
    for (final controller in [
      dog.nameController,
      dog.foodController,
      dog.medicalController,
      dog.vetController,
      dog.enrichmentController,
    ]) {
      controller.addListener(_scheduleDraftSave);
    }
  }

  void _restoreDraft() {
    final draft = _cacheService.getIntakeDraft();
    if (draft == null) return;
    _restoringDraft = true;
    try {
      _phoneController.text = draft['phone_number'] as String? ?? '';
      _emergencyContactController.text =
          draft['emergency_contact_number'] as String? ?? '';
      _addressController.text = draft['address'] as String? ?? '';
      _postcodeController.text = draft['postcode'] as String? ?? '';
      _pickupController.text = draft['pickup_instructions'] as String? ?? '';
      _additionalInfoController.text =
          draft['additional_info'] as String? ?? '';
      final requestId = draft['submitted_request_id'];
      _submittedRequestId =
          requestId is num ? requestId.toInt() : int.tryParse('$requestId');

      final rows = draft['dogs'];
      if (rows is List && rows.isNotEmpty) {
        for (final dog in _dogs) {
          dog.dispose();
        }
        _dogs.clear();
        for (final row in rows.whereType<Map>()) {
          final map = Map<String, dynamic>.from(row);
          final intake = IntakeDog.fromJson(map);
          final dog = _DogEntry()
            ..nameController.text = intake.name
            ..foodController.text = intake.foodInstructions ?? ''
            ..medicalController.text = intake.medicalNotes ?? ''
            ..vetController.text = intake.registeredVet ?? ''
            ..enrichmentController.text = intake.enrichmentPlan ?? ''
            ..sex = intake.sex
            ..dateOfBirth = intake.dateOfBirth
            ..isSpayed = intake.isSpayed
            ..scheduleType = intake.scheduleType
            ..fortnightlyStartDate = intake.fortnightlyStartDate
            ..days.addAll(intake.daysInDaycare)
            ..lastVaccinationDate = intake.lastVaccinationDate
            ..lastFleaTreatmentDate = intake.lastFleaTreatmentDate
            ..lastWormTreatmentDate = intake.lastWormTreatmentDate
            ..consents = Map<String, bool>.from(intake.consents)
            ..serverId = (map['server_id'] as num?)?.toInt()
            ..certificateUploaded = map['certificate_uploaded'] == true
            ..certificateNeedsReattach =
                map['certificate_needs_reattach'] == true;
          _dogs.add(dog);
        }
        if (_dogs.isEmpty) {
          throw const FormatException('Saved draft contains no dogs');
        }
      }
      _draftRestored = true;
    } catch (_) {
      // A stale or damaged draft is only a convenience; start with a clean form.
      _submittedRequestId = null;
      for (final dog in _dogs) {
        dog.dispose();
      }
      _dogs
        ..clear()
        ..add(_DogEntry());
      for (final controller in _ownerControllers) {
        controller.clear();
      }
    } finally {
      _restoringDraft = false;
    }
  }

  void _scheduleDraftSave() {
    if (_restoringDraft || !mounted) return;
    _draftSaveTimer?.cancel();
    _draftSaveTimer = Timer(const Duration(milliseconds: 350), () {
      unawaited(_saveDraft());
    });
  }

  Map<String, dynamic> _draftPayload() => <String, dynamic>{
        'version': 1,
        'phone_number': _phoneController.text,
        'emergency_contact_number': _emergencyContactController.text,
        'address': _addressController.text,
        'postcode': _postcodeController.text,
        'pickup_instructions': _pickupController.text,
        'additional_info': _additionalInfoController.text,
        'submitted_request_id': _submittedRequestId,
        'dogs': [
          for (final dog in _dogs)
            {
              ...dog.toIntakeDog().toJson(),
              'server_id': dog.serverId,
              'certificate_uploaded': dog.certificateUploaded,
              'certificate_needs_reattach':
                  (dog.certificate != null && !dog.certificateUploaded) ||
                      dog.certificateNeedsReattach,
            },
        ],
      };

  Future<void> _saveDraft({bool force = false}) async {
    if (_restoringDraft || (!mounted && !force) || _clearDraftOnDispose) return;
    try {
      await _cacheService.saveIntakeDraft(
        _draftPayload(),
        session: _draftSession,
      );
    } catch (_) {
      // Form completion must keep working if local storage is unavailable.
    }
  }

  Future<void> _clearDraft() async {
    _draftSaveTimer?.cancel();
    _clearDraftOnDispose = true;
    try {
      await _cacheService.clearIntakeDraft(session: _draftSession);
    } catch (_) {
      // The server submission succeeded; stale local cleanup can be retried
      // the next time the form opens.
    }
  }

  Future<void> _prefillFromProfile() async {
    try {
      final profile = await _dataService.getProfile();
      if (!mounted) return;
      setState(() {
        _postcodeLookupEnabled = profile.postcodeLookupEnabled;
        if (_phoneController.text.isEmpty) {
          _phoneController.text = profile.phoneNumber ?? '';
        }
        if (_addressController.text.isEmpty) {
          _addressController.text = profile.address ?? '';
        }
      });
    } catch (e) {
      debugPrint('Failed to prefill booking form: $e');
    }
  }

  Future<void> _lookUpHomePostcode() async {
    final address = await showPostcodeLookup(context, _dataService);
    if (address == null || !mounted) return;
    setState(() => _addressController.text = address);
  }

  Future<void> _lookUpVetPostcode(_DogEntry dog) async {
    final address = await showPostcodeLookup(context, _dataService);
    if (address == null || !mounted) return;
    final existing = dog.vetController.text.trimRight();
    setState(() {
      dog.vetController.text =
          existing.isEmpty ? address : '$existing\n$address';
    });
  }

  void _addDog() {
    final dog = _DogEntry();
    _watchDogDraft(dog);
    setState(() => _dogs.add(dog));
    _scheduleDraftSave();
  }

  void _removeDog(int index) {
    setState(() {
      final removed = _dogs.removeAt(index);
      removed.dispose();
    });
    _scheduleDraftSave();
  }

  Future<void> _pickCertificate(_DogEntry dog) async {
    final picked = await pickVaccinationCertificate(context);
    if (picked == null || !mounted) return;
    setState(() {
      dog.certificate = picked;
      dog.certificateUploaded = false;
      dog.certificateNeedsReattach = false;
    });
    _scheduleDraftSave();
  }

  Future<void> _pickVaccinationDate(_DogEntry dog) async {
    final now = DateTime.now();
    final picked = await showDatePicker(
      context: context,
      initialDate: dog.lastVaccinationDate ?? now,
      firstDate: DateTime(now.year - 3),
      lastDate: now,
      helpText: 'Date of last vaccination',
    );
    if (picked != null && mounted) {
      setState(() => dog.lastVaccinationDate = picked);
      _scheduleDraftSave();
    }
  }

  Future<void> _submit() async {
    if (!validateFormAndReveal(_formKey)) return;

    setState(() => _isSubmitting = true);
    _DogEntry? uploading;
    try {
      if (_submittedRequestId == null) {
        final request = await _dataService.submitIntakeRequest(
          phoneNumber: _phoneController.text.trim(),
          emergencyContactNumber: _emergencyContactController.text.trim(),
          address: _addressController.text.trim(),
          postcode: _postcodeController.text.trim().toUpperCase(),
          pickupInstructions: _pickupController.text.trim(),
          additionalInfo: _additionalInfoController.text.trim(),
          dogs: _dogs.map((d) => d.toIntakeDog()).toList(),
        );
        _submittedRequestId = request.id;
        // The server keeps the dogs in the order they were sent.
        for (var i = 0; i < _dogs.length && i < request.dogs.length; i++) {
          _dogs[i].serverId = request.dogs[i].id;
        }
        if (mounted) setState(() {});
        await _saveDraft();
      }
      for (final dog in _dogs) {
        final picked = dog.certificate;
        if (dog.certificateUploaded || dog.serverId == null || picked == null)
          continue;
        uploading = dog;
        await _dataService.uploadIntakeCertificate(
          requestId: _submittedRequestId!,
          intakeDogId: dog.serverId!,
          bytes: picked.bytes,
          filename: picked.name,
          vaccinationDate: dog.lastVaccinationDate,
        );
        dog.certificateUploaded = true;
        _scheduleDraftSave();
      }
      if (mounted) {
        await _clearDraft();
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(
            content:
                Text('Booking form submitted! Staff will review it shortly.'),
            backgroundColor: AppColors.success,
          ),
        );
        Navigator.pop(context, true);
      }
    } catch (e) {
      _scheduleDraftSave();
      if (mounted) {
        final message = e.toString().replaceFirst('Exception: ', '');
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(uploading == null
                ? message
                : "Your form is in, but ${uploading.nameController.text.trim()}'s certificate "
                    "didn't upload: $message Tap Submit to try again."),
            backgroundColor: AppColors.error,
            duration: const Duration(seconds: 6),
          ),
        );
      }
    } finally {
      if (mounted) setState(() => _isSubmitting = false);
    }
  }

  /// The required certificate, as a FormField so the form's validate() covers
  /// it and the error reads inline like every other required field.
  Widget _certificateField(_DogEntry dog) {
    return FormField<PickedCertificate>(
      validator: (_) => dog.certificate == null && !dog.certificateUploaded
          ? "Please attach your dog's vaccination certificate"
          : null,
      builder: (state) {
        final picked = dog.certificate;
        final date = dog.lastVaccinationDate;
        return Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            const Text(
              'Vaccination certificate',
              style: TextStyle(fontSize: 14, color: Colors.grey),
            ),
            const SizedBox(height: 4),
            Text(
              "A photo of the vet's card or the PDF. We need it on file for our licence "
              "records before your dog's first day.",
              style: TextStyle(fontSize: 12, color: Colors.grey[600]),
            ),
            ListTile(
              contentPadding: EdgeInsets.zero,
              leading: Picon(
                picked == null && !dog.certificateUploaded
                    ? PiconsDuotone.paperclip
                    : PiconsDuotone.checkCircle,
                color: picked == null
                    ? dog.certificateUploaded
                        ? AppColors.success
                        : (state.hasError ? AppColors.error : AppColors.primary)
                    : AppColors.success,
              ),
              title: Text(
                picked != null
                    ? picked.name
                    : dog.certificateUploaded
                        ? 'Certificate attached'
                        : dog.certificateNeedsReattach
                            ? 'Reattach certificate (required)'
                            : 'Attach certificate (required)',
                style: TextStyle(
                  color: picked == null && !dog.certificateUploaded
                      ? AppColors.primary
                      : null,
                  fontWeight: FontWeight.w600,
                ),
                overflow: TextOverflow.ellipsis,
              ),
              subtitle: picked == null
                  ? dog.certificateUploaded
                      ? const Text('Saved with your booking form')
                      : dog.certificateNeedsReattach
                          ? const Text(
                              'Please choose the file again to finish your form')
                          : null
                  : Text(
                      '${(picked.bytes.length / 1024).round()} KB · tap to change'),
              trailing: picked == null
                  ? null
                  : IconButton(
                      icon: const Picon(PiconsDuotone.x),
                      tooltip: 'Remove',
                      onPressed: dog.certificateUploaded || _isSubmitting
                          ? null
                          : () {
                              setState(() => dog.certificate = null);
                              state.didChange(null);
                              _scheduleDraftSave();
                            },
                    ),
              onTap: _isSubmitting
                  ? null
                  : () async {
                      await _pickCertificate(dog);
                      if (mounted && dog.certificate != null) {
                        state.didChange(dog.certificate);
                      }
                    },
            ),
            if (state.hasError)
              Padding(
                padding: const EdgeInsets.only(bottom: 8),
                child: Text(
                  state.errorText!,
                  style: TextStyle(
                      fontSize: 12, color: Theme.of(context).colorScheme.error),
                ),
              ),
            InkWell(
              onTap: _isSubmitting ? null : () => _pickVaccinationDate(dog),
              child: InputDecorator(
                decoration: InputDecoration(
                  labelText: 'Date of last vaccination (optional)',
                  prefixIcon: const Picon(PiconsDuotone.syringe),
                  suffixIcon: date == null
                      ? null
                      : IconButton(
                          tooltip: 'Clear',
                          icon: const Picon(PiconsDuotone.x),
                          onPressed: _isSubmitting
                              ? null
                              : () {
                                  setState(
                                      () => dog.lastVaccinationDate = null);
                                  _scheduleDraftSave();
                                },
                        ),
                ),
                child: Text(
                  date == null
                      ? 'Not set'
                      : '${date.day.toString().padLeft(2, '0')}/${date.month.toString().padLeft(2, '0')}/${date.year}',
                ),
              ),
            ),
          ],
        );
      },
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('New Dog Booking Form')),
      body: PageBody(
          child: Form(
        key: _formKey,
        child: FormScrollBody(
          children: [
            Container(
              padding: const EdgeInsets.all(12),
              decoration: BoxDecoration(
                color: AppColors.primary.withOpacity(0.1),
                borderRadius: BorderRadius.circular(8),
                border:
                    Border.all(color: AppColors.primaryLight.withOpacity(0.4)),
              ),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Picon(PiconsDuotone.info,
                          color: AppColors.primary, size: 20),
                      const SizedBox(width: 8),
                      Expanded(
                        child: Text(
                          "This form is for a dog that hasn't been to Paws 4 Thought "
                          'before. Tell us about you and your dog(s) and staff will '
                          'confirm your place.',
                          style:
                              TextStyle(color: AppColors.primary, fontSize: 13),
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 4),
                  // The wrong form here hands staff a duplicate dog, so the
                  // other door is right in the banner.
                  Align(
                    alignment: Alignment.centerRight,
                    child: TextButton.icon(
                      icon: const Picon(PiconsDuotone.link, size: 16),
                      label: const Text(
                          'Already come to daycare? Link my dog instead'),
                      onPressed: _intakeFieldsLocked
                          ? null
                          : () => Navigator.pushReplacement(
                                context,
                                MaterialPageRoute(
                                    builder: (_) => const LinkDogScreen()),
                              ),
                      style: TextButton.styleFrom(
                        padding: const EdgeInsets.symmetric(horizontal: 8),
                        visualDensity: VisualDensity.compact,
                      ),
                    ),
                  ),
                ],
              ),
            ),
            const SizedBox(height: 16),
            Container(
              padding: const EdgeInsets.all(12),
              decoration: BoxDecoration(
                color: Theme.of(context)
                    .colorScheme
                    .surfaceContainerHighest
                    .withValues(alpha: 0.45),
                borderRadius: BorderRadius.circular(8),
              ),
              child: Text(
                _requestAlreadySaved
                    ? 'Your form is saved. Attach any missing certificates and submit to finish.'
                    : _draftRestored
                        ? 'We restored your saved draft. Any certificate file you selected before leaving needs to be selected again.'
                        : 'Your answers save automatically on this device. Certificate files are not saved, so select them again if you return later.',
                style: Theme.of(context).textTheme.bodySmall,
              ),
            ),
            const SizedBox(height: 16),
            const Text(
              'Your Details',
              style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold),
            ),
            const SizedBox(height: 12),
            TextFormField(
              controller: _phoneController,
              readOnly: _intakeFieldsLocked,
              decoration: const InputDecoration(
                labelText: 'Phone Number',
                prefixIcon: Picon(PiconsDuotone.phone),
              ),
              keyboardType: TextInputType.phone,
              validator: (v) => (v?.trim().isEmpty ?? true) ? 'Required' : null,
            ),
            const SizedBox(height: 16),
            TextFormField(
              controller: _emergencyContactController,
              readOnly: _intakeFieldsLocked,
              decoration: const InputDecoration(
                labelText: 'Emergency Contact Number',
                hintText:
                    "If we can't reach you — e.g. 07700 900123 (Sue, neighbour)",
                prefixIcon: Picon(PiconsDuotone.firstAidKit),
              ),
              keyboardType: TextInputType.phone,
              validator: (v) => (v?.trim().isEmpty ?? true) ? 'Required' : null,
            ),
            const SizedBox(height: 16),
            TextFormField(
              controller: _addressController,
              readOnly: _intakeFieldsLocked,
              decoration: const InputDecoration(
                labelText: 'Home Address',
                hintText: 'Where we pick up and drop off your dog(s)',
                prefixIcon: Picon(PiconsDuotone.house),
              ),
              textCapitalization: TextCapitalization.words,
              maxLines: 3,
              validator: (v) => (v?.trim().isEmpty ?? true) ? 'Required' : null,
            ),
            if (_postcodeLookupEnabled)
              Align(
                alignment: Alignment.centerLeft,
                child: TextButton.icon(
                  onPressed: _intakeFieldsLocked ? null : _lookUpHomePostcode,
                  icon: const Picon(PiconsDuotone.mapPin, size: 18),
                  label: const Text('Look up postcode'),
                ),
              ),
            const SizedBox(height: 12),
            TextFormField(
              controller: _postcodeController,
              readOnly: _intakeFieldsLocked,
              decoration: const InputDecoration(
                labelText: 'Postcode',
                hintText: 'e.g. SL7 2HE',
                prefixIcon: Picon(PiconsDuotone.mapPin),
              ),
              textCapitalization: TextCapitalization.characters,
              validator: (v) => (v?.trim().isEmpty ?? true) ? 'Required' : null,
            ),
            const SizedBox(height: 16),
            TextFormField(
              controller: _pickupController,
              readOnly: _intakeFieldsLocked,
              decoration: const InputDecoration(
                labelText: 'Pickup Instructions (Optional)',
                hintText:
                    'Keys, gates, where the dog waits — saved to each dog, editable later',
                prefixIcon: Picon(PiconsDuotone.key),
              ),
              maxLines: 3,
            ),
            const SizedBox(height: 24),
            const Text(
              'Your Dogs',
              style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold),
            ),
            const SizedBox(height: 12),
            for (int i = 0; i < _dogs.length; i++) _buildDogCard(i),
            Align(
              alignment: Alignment.centerLeft,
              child: TextButton.icon(
                onPressed: _intakeFieldsLocked ? null : _addDog,
                icon: const Picon(PiconsDuotone.plus, size: 18),
                label: const Text('Add another dog'),
              ),
            ),
            const SizedBox(height: 24),
            const Text(
              'Anything Else?',
              style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold),
            ),
            const SizedBox(height: 12),
            TextFormField(
              controller: _additionalInfoController,
              readOnly: _intakeFieldsLocked,
              decoration: const InputDecoration(
                labelText: 'Additional Information (Optional)',
                hintText: 'Anything else staff should know',
                prefixIcon: Picon(PiconsDuotone.notePencil),
              ),
              maxLines: 4,
            ),
            const SizedBox(height: 32),
            ElevatedButton.icon(
              onPressed: _isSubmitting ? null : _submit,
              icon: _isSubmitting
                  ? const SizedBox(
                      width: 20,
                      height: 20,
                      child: CircularProgressIndicator(strokeWidth: 2),
                    )
                  : Picon(PiconsDuotone.paperPlaneTilt),
              label:
                  Text(_isSubmitting ? 'Submitting...' : 'Submit Booking Form'),
              style: ElevatedButton.styleFrom(
                padding: const EdgeInsets.symmetric(vertical: 16),
              ),
            ),
            const SizedBox(height: 16),
          ],
        ),
      )),
    );
  }

  Widget _buildDogCard(int index) {
    final dog = _dogs[index];
    return Card(
      margin: const EdgeInsets.only(bottom: 16),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Row(
              children: [
                Picon(PiconsDuotone.pawPrint, color: AppColors.primary),
                const SizedBox(width: 8),
                Expanded(
                  child: Text(
                    'Dog ${index + 1}',
                    style: const TextStyle(
                        fontSize: 15, fontWeight: FontWeight.bold),
                  ),
                ),
                if (_dogs.length > 1)
                  IconButton(
                    icon: const Picon(PiconsDuotone.trash, size: 20),
                    tooltip: 'Remove this dog',
                    onPressed:
                        _intakeFieldsLocked ? null : () => _removeDog(index),
                  ),
              ],
            ),
            const SizedBox(height: 8),
            TextFormField(
              controller: dog.nameController,
              readOnly: _intakeFieldsLocked,
              decoration: const InputDecoration(
                labelText: 'Dog Name',
                prefixIcon: Picon(PiconsDuotone.pawPrint),
              ),
              textCapitalization: TextCapitalization.words,
              validator: (v) => (v?.trim().isEmpty ?? true) ? 'Required' : null,
            ),
            const SizedBox(height: 12),
            DropdownButtonFormField<DogSex?>(
              value: dog.sex,
              decoration: const InputDecoration(
                labelText: 'Sex',
                prefixIcon: Picon(PiconsDuotone.dog),
              ),
              items: const [
                DropdownMenuItem(value: null, child: Text('Unknown')),
                DropdownMenuItem(value: DogSex.male, child: Text('Male')),
                DropdownMenuItem(value: DogSex.female, child: Text('Female')),
              ],
              onChanged: _intakeFieldsLocked
                  ? null
                  : (value) {
                      setState(() => dog.sex = value);
                      _scheduleDraftSave();
                    },
            ),
            const SizedBox(height: 12),
            InkWell(
              onTap: _intakeFieldsLocked
                  ? null
                  : () async {
                      final now = DateTime.now();
                      final picked = await showDatePicker(
                        context: context,
                        initialDate: dog.dateOfBirth ??
                            DateTime(now.year - 2, now.month, now.day),
                        firstDate: DateTime(now.year - 30),
                        lastDate: now,
                      );
                      if (picked != null && mounted) {
                        setState(() => dog.dateOfBirth = picked);
                        _scheduleDraftSave();
                      }
                    },
              child: InputDecorator(
                decoration: InputDecoration(
                  labelText: 'Date of birth',
                  prefixIcon: const Picon(PiconsDuotone.cake),
                  suffixIcon: dog.dateOfBirth == null
                      ? null
                      : IconButton(
                          tooltip: 'Clear',
                          icon: const Picon(PiconsDuotone.x),
                          onPressed: _intakeFieldsLocked
                              ? null
                              : () {
                                  setState(() => dog.dateOfBirth = null);
                                  _scheduleDraftSave();
                                },
                        ),
                ),
                child: Text(
                  dog.dateOfBirth == null
                      ? 'Not set'
                      : '${dog.dateOfBirth!.day.toString().padLeft(2, '0')}/${dog.dateOfBirth!.month.toString().padLeft(2, '0')}/${dog.dateOfBirth!.year}',
                ),
              ),
            ),
            const SizedBox(height: 4),
            SwitchListTile.adaptive(
              contentPadding: EdgeInsets.zero,
              title: const Text('Spayed / Neutered'),
              secondary: const Picon(PiconsDuotone.heart),
              value: dog.isSpayed,
              onChanged: _intakeFieldsLocked
                  ? null
                  : (v) {
                      setState(() => dog.isSpayed = v);
                      _scheduleDraftSave();
                    },
            ),
            const SizedBox(height: 4),
            TextFormField(
              controller: dog.foodController,
              readOnly: _intakeFieldsLocked,
              decoration: const InputDecoration(
                labelText: 'Food Instructions (Optional)',
                hintText: 'e.g., 1 cup dry food twice a day',
                prefixIcon: Picon(PiconsDuotone.forkKnife),
              ),
              maxLines: 3,
            ),
            const SizedBox(height: 12),
            TextFormField(
              controller: dog.medicalController,
              readOnly: _intakeFieldsLocked,
              decoration: const InputDecoration(
                labelText: 'Medical Notes / Allergies (Optional)',
                hintText: 'e.g., allergies, medication, injuries',
                prefixIcon: Picon(PiconsDuotone.firstAid),
              ),
              maxLines: 3,
            ),
            const SizedBox(height: 12),
            TextFormField(
              controller: dog.vetController,
              readOnly: _intakeFieldsLocked,
              decoration: const InputDecoration(
                labelText: 'Registered Vet',
                hintText: 'Practice name, address and phone number',
                helperText:
                    'The vet we would use for your dog (licence condition 9.8)',
                prefixIcon: Picon(PiconsDuotone.stethoscope),
              ),
              validator: (v) => (v?.trim().isEmpty ?? true) ? 'Required' : null,
              textCapitalization: TextCapitalization.words,
              maxLines: 3,
            ),
            if (_postcodeLookupEnabled)
              Align(
                alignment: Alignment.centerLeft,
                child: TextButton.icon(
                  onPressed: _intakeFieldsLocked
                      ? null
                      : () => _lookUpVetPostcode(dog),
                  icon: const Picon(PiconsDuotone.mapPin, size: 18),
                  label: const Text('Look up postcode'),
                ),
              ),
            const SizedBox(height: 16),
            _certificateField(dog),
            const SizedBox(height: 16),
            AbsorbPointer(
              absorbing: _intakeFieldsLocked,
              child: OptionalDateField(
                label: 'Last flea treatment',
                icon: PiconsDuotone.bug,
                value: dog.lastFleaTreatmentDate,
                onChanged: (date) {
                  setState(() => dog.lastFleaTreatmentDate = date);
                  _scheduleDraftSave();
                },
                required: true,
              ),
            ),
            const SizedBox(height: 12),
            AbsorbPointer(
              absorbing: _intakeFieldsLocked,
              child: OptionalDateField(
                label: 'Last worm treatment',
                icon: PiconsDuotone.pill,
                value: dog.lastWormTreatmentDate,
                onChanged: (date) {
                  setState(() => dog.lastWormTreatmentDate = date);
                  _scheduleDraftSave();
                },
                required: true,
              ),
            ),
            const SizedBox(height: 16),
            const Text(
              'How often would they attend?',
              style: TextStyle(fontSize: 14, color: Colors.grey),
            ),
            const SizedBox(height: 8),
            Wrap(
              spacing: 8,
              children: ScheduleType.values.map((type) {
                final isSelected = dog.scheduleType == type;
                return ChoiceChip(
                  label: Text(type.displayName),
                  selected: isSelected,
                  onSelected: _intakeFieldsLocked
                      ? null
                      : (selected) {
                          if (selected) {
                            setState(() {
                              dog.scheduleType = type;
                              if (type == ScheduleType.adHoc) dog.days.clear();
                            });
                            _scheduleDraftSave();
                          }
                        },
                  avatar: isSelected
                      ? Picon(PiconsFill.checkCircle, size: 18)
                      : null,
                  backgroundColor: Colors.grey[200],
                  selectedColor: AppColors.primaryLight.withOpacity(0.2),
                );
              }).toList(),
            ),
            if (dog.scheduleType != ScheduleType.adHoc) ...[
              const SizedBox(height: 16),
              FormField<Set<Weekday>>(
                validator: (_) => dog.days.isEmpty
                    ? 'Choose at least one regular daycare day.'
                    : null,
                builder: (state) => Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    const Text(
                      'Which days would they attend?',
                      style: TextStyle(fontSize: 14, color: Colors.grey),
                    ),
                    const SizedBox(height: 8),
                    Wrap(
                      spacing: 8,
                      runSpacing: 8,
                      children: Weekday.values.map((day) {
                        final isSelected = dog.days.contains(day);
                        return FilterChip(
                          label: Text(day.displayName),
                          selected: isSelected,
                          onSelected: _intakeFieldsLocked
                              ? null
                              : (selected) {
                                  setState(() {
                                    if (selected) {
                                      dog.days.add(day);
                                    } else {
                                      dog.days.remove(day);
                                    }
                                  });
                                  state.didChange(dog.days);
                                  _scheduleDraftSave();
                                },
                          avatar: isSelected
                              ? Picon(PiconsFill.checkCircle, size: 18)
                              : null,
                          backgroundColor: Colors.grey[200],
                          selectedColor:
                              AppColors.primaryLight.withOpacity(0.2),
                        );
                      }).toList(),
                    ),
                    if (state.hasError)
                      Padding(
                        padding: const EdgeInsets.only(top: 6),
                        child: Text(
                          state.errorText!,
                          style: TextStyle(
                              color: Theme.of(context).colorScheme.error,
                              fontSize: 12),
                        ),
                      ),
                  ],
                ),
              ),
            ],
            if (dog.scheduleType == ScheduleType.fortnightly) ...[
              const SizedBox(height: 16),
              FormField<DateTime>(
                validator: (_) => dog.fortnightlyStartDate == null
                    ? 'Choose the first attendance week for this schedule.'
                    : null,
                builder: (state) => FortnightlyStartWeekField(
                  value: dog.fortnightlyStartDate,
                  errorText: state.errorText,
                  onChanged: (date) {
                    setState(() => dog.fortnightlyStartDate = date);
                    state.didChange(date);
                    _scheduleDraftSave();
                  },
                ),
              ),
            ],
            const SizedBox(height: 16),
            TextFormField(
              controller: dog.enrichmentController,
              readOnly: _intakeFieldsLocked,
              decoration: const InputDecoration(
                labelText: 'Enrichment',
                hintText:
                    'What they enjoy and need — grooming, socialisation and play',
                helperText: 'Licence condition 7.1',
                helperMaxLines: 2,
                prefixIcon: Picon(PiconsDuotone.handHeart),
              ),
              maxLines: 3,
              validator: (v) => (v?.trim().isEmpty ?? true) ? 'Required' : null,
            ),
            const SizedBox(height: 16),
            // Rebuilt as the name is typed, so the questions say whose
            // consent it is without the whole form rebuilding per keystroke.
            AbsorbPointer(
              absorbing: _intakeFieldsLocked,
              child: ListenableBuilder(
                listenable: dog.nameController,
                builder: (context, _) => ConsentAnswersField(
                  intro: 'Do you consent to ${_consentName(dog)}…',
                  answers: dog.consents,
                  onChanged: (answers) {
                    setState(() => dog.consents = answers);
                    _scheduleDraftSave();
                  },
                  requireAll: true,
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  static String _consentName(_DogEntry dog) {
    final name = dog.nameController.text.trim();
    return name.isEmpty ? 'your dog' : name;
  }
}
