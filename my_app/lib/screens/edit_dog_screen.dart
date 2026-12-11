import 'dart:typed_data';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:picons/picons.dart';
import 'package:image_picker/image_picker.dart';
import 'package:cached_network_image/cached_network_image.dart';
import '../models/dog.dart';
import '../models/consents.dart';
import '../models/vaccination_certificate.dart';
import '../services/data_service.dart';
import '../services/service_locator.dart';
import '../constants/app_colors.dart';
import '../widgets/dog_health_fields.dart';
import '../widgets/fortnightly_start_week_field.dart';
import '../widgets/postcode_lookup_dialog.dart';
import '../widgets/alternative_addresses_section.dart';
import '../widgets/transport_default_row.dart';
import '../widgets/page_body.dart';
import '../widgets/dog_contact_rules.dart';
import '../widgets/vaccination_certificate_picker.dart';
import '../widgets/vaccination_certificate_tile.dart';
import 'vaccination_certificate_screen.dart';

class EditDogScreen extends StatefulWidget {
  final Dog dog;

  const EditDogScreen({super.key, required this.dog});

  @override
  State<EditDogScreen> createState() => _EditDogScreenState();
}

class _EditDogScreenState extends State<EditDogScreen> {
  final DataService _dataService = getIt<DataService>();
  final ImagePicker _picker = ImagePicker();
  bool _isSaving = false;

  late TextEditingController _nameController;
  late TextEditingController _foodController;
  late TextEditingController _medicalController;
  late TextEditingController _vetController;
  late TextEditingController _contactNumberController;
  late TextEditingController _emergencyContactController;
  late TextEditingController _addressController;
  late TextEditingController _postcodeController;
  late TextEditingController _accessController;
  late TextEditingController _vanPlacementController;
  late TextEditingController _generalNotesController;

  // Photo state
  String? _currentImageUrl;
  Uint8List? _newImageBytes;
  String? _newImageName;
  bool _deletePhoto = false;
  Set<Weekday> _selectedDays = {};
  DropoffTime? _selectedDropoffTime;
  ScheduleType _selectedScheduleType = ScheduleType.weekly;
  DateTime? _fortnightlyStartDate;
  bool _isStaff = false;

  /// Set once a client tries to save with a contact number blank, so the
  /// fields show their errors (this screen has no Form to validate).
  bool _showContactErrors = false;

  /// Licence details the owner owes and left blank on their last Save
  /// (`licenceDetailsStillBlank`); staff are never held to them.
  List<String> _blankDetails = const [];
  bool _ownerBringsDefault = false;
  bool _ownerCollectsDefault = false;
  TimeOfDay? _ownerBringsDefaultTime;
  TimeOfDay? _ownerCollectsDefaultTime;
  DogSex? _selectedSex;
  DateTime? _selectedDateOfBirth;
  DateTime? _selectedLastVaccination;
  DateTime? _lastFleaTreatment;
  DateTime? _lastWormTreatment;
  Map<String, bool> _consents = {};
  final _enrichmentController = TextEditingController();
  bool _isSpayed = false;
  bool _postcodeLookupEnabled = false;
  int? _myUserId;

  /// Payment managers can override the per-day daycare rate for this dog.
  bool _canManagePayments = false;
  late TextEditingController _dailyRateController;

  // Vaccination certificate state. Existing certificates are listed from the
  // server; a newly picked one is held here and uploaded when the form is
  // saved, so "nothing changes until Save" holds for the certificate too.
  List<VaccinationCertificate> _certificates = [];
  bool _loadingCertificates = true;
  Uint8List? _newCertificateBytes;
  String? _newCertificateName;

  @override
  void initState() {
    super.initState();
    _nameController = TextEditingController(text: widget.dog.name);
    _foodController =
        TextEditingController(text: widget.dog.foodInstructions ?? '');
    _medicalController =
        TextEditingController(text: widget.dog.medicalNotes ?? '');
    _vetController =
        TextEditingController(text: widget.dog.registeredVet ?? '');
    _contactNumberController =
        TextEditingController(text: widget.dog.contactNumber ?? '');
    _emergencyContactController =
        TextEditingController(text: widget.dog.emergencyContactNumber ?? '');
    _addressController = TextEditingController(text: widget.dog.address ?? '');
    _postcodeController =
        TextEditingController(text: widget.dog.postcode ?? '');
    _accessController =
        TextEditingController(text: widget.dog.accessInstructions ?? '');
    _vanPlacementController =
        TextEditingController(text: widget.dog.vanPlacement ?? '');
    _generalNotesController =
        TextEditingController(text: widget.dog.generalNotes ?? '');
    _dailyRateController = TextEditingController(
        text: widget.dog.dailyRate == null
            ? ''
            : widget.dog.dailyRate!.toStringAsFixed(2));
    _currentImageUrl = widget.dog.profileImageUrl;
    _selectedDays = Set.from(widget.dog.daysInDaycare);
    _selectedDropoffTime = widget.dog.preferredDropoffTime;
    _selectedScheduleType = widget.dog.scheduleType;
    _fortnightlyStartDate = widget.dog.fortnightlyStartDate;
    _ownerBringsDefault = widget.dog.ownerBringsDefault;
    _ownerCollectsDefault = widget.dog.ownerCollectsDefault;
    _ownerBringsDefaultTime = widget.dog.ownerBringsDefaultTime;
    _ownerCollectsDefaultTime = widget.dog.ownerCollectsDefaultTime;
    _selectedSex = widget.dog.sex;
    _selectedDateOfBirth = widget.dog.dateOfBirth;
    _selectedLastVaccination = widget.dog.lastVaccinationDate;
    _lastFleaTreatment = widget.dog.lastFleaTreatmentDate;
    _lastWormTreatment = widget.dog.lastWormTreatmentDate;
    _consents = Map.of(widget.dog.consents);
    _enrichmentController.text = widget.dog.enrichmentPlan ?? '';
    _isSpayed = widget.dog.isSpayed;
    _checkUserRole();
    _loadCertificates();
  }

  Future<void> _loadCertificates() async {
    try {
      final certificates =
          await _dataService.getVaccinationCertificates(widget.dog.id);
      if (!mounted) return;
      setState(() {
        _certificates = certificates;
        _loadingCertificates = false;
      });
    } catch (e) {
      debugPrint('Error loading vaccination certificates: $e');
      if (mounted) setState(() => _loadingCertificates = false);
    }
  }

  @override
  void dispose() {
    _nameController.dispose();
    _foodController.dispose();
    _enrichmentController.dispose();
    _medicalController.dispose();
    _vetController.dispose();
    _contactNumberController.dispose();
    _emergencyContactController.dispose();
    _addressController.dispose();
    _postcodeController.dispose();
    _accessController.dispose();
    _vanPlacementController.dispose();
    _generalNotesController.dispose();
    _dailyRateController.dispose();
    super.dispose();
  }

  /// The override typed in, or null when blank (standard tier) — a
  /// non-numeric entry is treated as blank rather than sent.
  double? get _enteredDailyRate {
    final text = _dailyRateController.text.trim();
    if (text.isEmpty) return null;
    final value = double.tryParse(text);
    return (value == null || value < 0) ? null : value;
  }

  Future<void> _checkUserRole() async {
    try {
      final profile = await _dataService.getProfile();
      if (!mounted) return;
      setState(() {
        _isStaff = profile.isStaff;
        _canManagePayments = profile.isStaff && profile.canManagePayments;
        _postcodeLookupEnabled = profile.postcodeLookupEnabled;
        _myUserId = profile.userId;
      });
    } catch (e) {
      debugPrint('Error checking user role: $e');
    }
  }

  /// Client-only "Required" under a blank contact field once they've tried
  /// to save; staff never see it.
  String? _contactErrorText(TextEditingController controller) {
    if (!_showContactErrors) return null;
    return dogContactValidator(controller.text, isStaff: _isStaff);
  }

  List<String> _stillBlankDetails() => licenceDetailsStillBlank(
        widget.dog.missingDetails,
        vet: _vetController.text,
        fleaTreatment: _lastFleaTreatment,
        wormTreatment: _lastWormTreatment,
        enrichmentPlan: _enrichmentController.text,
        consents: _consents,
      );

  /// "Required" under a licence detail the owner left blank on Save; cleared
  /// as soon as it is filled in.
  String? _detailError(String field) =>
      _blankDetails.contains(field) && _stillBlankDetails().contains(field)
          ? 'Required'
          : null;

  Future<void> _lookUpVetPostcode() async {
    final address = await showPostcodeLookup(context, _dataService);
    if (address == null || !mounted) return;
    final existing = _vetController.text.trimRight();
    setState(() {
      _vetController.text = existing.isEmpty ? address : '$existing\n$address';
    });
  }

  Future<void> _lookUpHomeAddressPostcode() async {
    final address = await showPostcodeLookup(context, _dataService);
    if (address == null || !mounted) return;
    setState(() {
      _addressController.text = address;
    });
  }

  Future<void> _pickImage(ImageSource source) async {
    try {
      final XFile? image = await _picker.pickImage(
        source: source,
        maxWidth: 800,
        maxHeight: 800,
        imageQuality: 85,
      );
      if (image != null) {
        final bytes = await image.readAsBytes();
        if (!mounted) return;
        setState(() {
          _newImageBytes = bytes;
          _newImageName = image.name;
          _deletePhoto = false;
        });
      }
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Failed to pick image: $e')),
        );
      }
    }
  }

  Future<void> _pickCertificate() async {
    final picked = await pickVaccinationCertificate(context, picker: _picker);
    if (picked == null || !mounted) return;
    setState(() {
      _newCertificateBytes = picked.bytes;
      _newCertificateName = picked.name;
    });
  }

  Future<void> _openCertificate(VaccinationCertificate certificate) async {
    final removed = await Navigator.push<bool>(
      context,
      MaterialPageRoute(
        builder: (_) => VaccinationCertificateScreen(
          certificate: certificate,
          canRemove:
              certificate.canBeRemovedBy(userId: _myUserId, isStaff: _isStaff),
        ),
      ),
    );
    if (removed == true && mounted) _loadCertificates();
  }

  /// Uploads the picked certificate, if any. Returns false if it failed, so
  /// the caller keeps the screen open for a retry — the rest of the form has
  /// already been saved, and saving again is harmless.
  Future<bool> _uploadPendingCertificate() async {
    final bytes = _newCertificateBytes;
    final name = _newCertificateName;
    if (bytes == null || name == null) return true;
    try {
      await _dataService.uploadVaccinationCertificate(
        dogId: widget.dog.id,
        bytes: bytes,
        filename: name,
        vaccinationDate: _selectedLastVaccination,
      );
      _newCertificateBytes = null;
      _newCertificateName = null;
      return true;
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
              content: Text(
                  'Certificate not saved: ${e.toString().replaceFirst('Exception: ', '')}')),
        );
      }
      return false;
    }
  }

  void _showImageSourceDialog() {
    showModalBottomSheet(
      context: context,
      builder: (context) => SafeArea(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            ListTile(
              leading: Picon(PiconsDuotone.camera),
              title: const Text('Take Photo'),
              onTap: () {
                Navigator.pop(context);
                _pickImage(ImageSource.camera);
              },
            ),
            ListTile(
              leading: Picon(PiconsDuotone.images),
              title: const Text('Choose from Gallery'),
              onTap: () {
                Navigator.pop(context);
                _pickImage(ImageSource.gallery);
              },
            ),
            if (_currentImageUrl != null || _newImageBytes != null)
              ListTile(
                leading: Picon(PiconsDuotone.trash, color: Colors.red),
                title: const Text('Remove Photo',
                    style: TextStyle(color: Colors.red)),
                onTap: () {
                  Navigator.pop(context);
                  setState(() {
                    _newImageBytes = null;
                    _newImageName = null;
                    _deletePhoto = true;
                  });
                },
              ),
          ],
        ),
      ),
    );
  }

  Future<void> _saveDog() async {
    if (_selectedScheduleType != ScheduleType.adHoc && _selectedDays.isEmpty) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text('Choose at least one regular daycare day.'),
          backgroundColor: AppColors.error,
        ),
      );
      return;
    }
    if (_selectedScheduleType == ScheduleType.fortnightly &&
        _fortnightlyStartDate == null) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text('Choose the first attendance week for this schedule.'),
          backgroundColor: AppColors.error,
        ),
      );
      return;
    }
    final missingContacts = missingDogContactFields(
      contactNumber: _contactNumberController.text,
      emergencyContactNumber: _emergencyContactController.text,
    );
    if (missingContacts.isNotEmpty) {
      if (_isStaff) {
        // Staff are warned, never blocked.
        if (!await confirmSaveWithoutContacts(context, missingContacts) ||
            !mounted) return;
      } else {
        // Clients must keep both numbers on file.
        setState(() => _showContactErrors = true);
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(
              'Please add a ${missingContacts.join(' and ').toLowerCase()}.'),
          backgroundColor: AppColors.error,
        ));
        return;
      }
    }

    if (!_isStaff) {
      final blank = _stillBlankDetails();
      setState(() => _blankDetails = blank);
      if (blank.isNotEmpty) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text('Please add: ${licenceDetailList(blank)}.'),
          backgroundColor: AppColors.error,
        ));
        return;
      }
    }

    setState(() {
      _isSaving = true;
    });

    try {
      final updatedDog = await _dataService.updateDog(
        widget.dog,
        name: _nameController.text,
        foodInstructions: _foodController.text,
        medicalNotes: _medicalController.text,
        registeredVet: _vetController.text,
        contactNumber: _contactNumberController.text.trim(),
        emergencyContactNumber: _emergencyContactController.text.trim(),
        address: _addressController.text,
        postcode: _postcodeController.text.trim().toUpperCase(),
        accessInstructions: _accessController.text,
        vanPlacement: _isStaff ? _vanPlacementController.text : null,
        generalNotes: _isStaff ? _generalNotesController.text : null,
        imageBytes: _newImageBytes,
        imageName: _newImageName,
        deletePhoto: _deletePhoto,
        daysInDaycare: _selectedDays.toList(),
        preferredDropoffTime: _selectedDropoffTime,
        clearPreferredDropoffTime: _selectedDropoffTime == null &&
            widget.dog.preferredDropoffTime != null,
        scheduleType: _selectedScheduleType,
        fortnightlyStartDate: _fortnightlyStartDate,
        ownerBringsDefault: _isStaff ? _ownerBringsDefault : null,
        ownerCollectsDefault: _isStaff ? _ownerCollectsDefault : null,
        ownerBringsDefaultTime: _isStaff ? _ownerBringsDefaultTime : null,
        ownerCollectsDefaultTime: _isStaff ? _ownerCollectsDefaultTime : null,
        sex: _selectedSex,
        dateOfBirth: _selectedDateOfBirth,
        clearDateOfBirth:
            _selectedDateOfBirth == null && widget.dog.dateOfBirth != null,
        lastVaccinationDate: _selectedLastVaccination,
        clearLastVaccinationDate: _selectedLastVaccination == null &&
            widget.dog.lastVaccinationDate != null,
        lastFleaTreatmentDate: _lastFleaTreatment,
        clearLastFleaTreatmentDate: _lastFleaTreatment == null &&
            widget.dog.lastFleaTreatmentDate != null,
        lastWormTreatmentDate: _lastWormTreatment,
        clearLastWormTreatmentDate: _lastWormTreatment == null &&
            widget.dog.lastWormTreatmentDate != null,
        consents: _consents,
        enrichmentPlan: _enrichmentController.text.trim(),
        isSpayed: _isStaff ? _isSpayed : null,
        dailyRate: _canManagePayments ? _enteredDailyRate : null,
        clearDailyRate: _canManagePayments &&
            _dailyRateController.text.trim().isEmpty &&
            widget.dog.dailyRate != null,
      );

      if (!await _uploadPendingCertificate()) return;

      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('Dog updated successfully')),
        );
        Navigator.pop(context, updatedDog);
      }
    } on DogUpdatePendingApprovalException {
      // The profile edits wait for staff; the certificate is the vet's
      // paperwork and goes straight on the file, where staff will see it.
      if (!await _uploadPendingCertificate()) return;
      if (mounted) {
        await showDialog(
          context: context,
          barrierDismissible: false,
          builder: (ctx) => AlertDialog(
            icon: Icon(Icons.hourglass_top_rounded,
                color: Colors.orange[700], size: 48),
            title: const Text('Changes Pending Approval'),
            content: const Text(
              'Your changes have been sent to the staff team for review. '
              'You\'ll receive a notification once they\'ve been approved.',
            ),
            actions: [
              FilledButton(
                onPressed: () => Navigator.pop(ctx),
                child: const Text('OK'),
              ),
            ],
          ),
        );
        if (mounted) Navigator.pop(context);
      }
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Failed to update: $e')),
        );
      }
    } finally {
      if (mounted) {
        setState(() {
          _isSaving = false;
        });
      }
    }
  }

  Widget _buildPhotoSection() {
    Widget imageWidget;

    if (_deletePhoto) {
      // Photo will be deleted
      imageWidget = Column(
        mainAxisAlignment: MainAxisAlignment.center,
        children: [
          Picon(PiconsDuotone.cameraPlus, size: 40, color: Colors.grey[600]),
          const SizedBox(height: 8),
          Text('Add Photo', style: TextStyle(color: Colors.grey[600])),
        ],
      );
    } else if (_newImageBytes != null) {
      // New photo selected
      imageWidget = ClipRRect(
        borderRadius: BorderRadius.circular(75),
        child: Image.memory(
          _newImageBytes!,
          fit: BoxFit.cover,
          width: 150,
          height: 150,
        ),
      );
    } else if (_currentImageUrl != null) {
      // Existing photo
      imageWidget = ClipRRect(
        borderRadius: BorderRadius.circular(75),
        child: CachedNetworkImage(
          imageUrl: _currentImageUrl!,
          fit: BoxFit.cover,
          width: 150,
          height: 150,
          placeholder: (context, url) =>
              const Center(child: CircularProgressIndicator()),
          errorWidget: (_, __, ___) => Picon(PiconsDuotone.warningCircle,
              size: 40, color: Colors.grey[600]),
        ),
      );
    } else {
      // No photo
      imageWidget = Column(
        mainAxisAlignment: MainAxisAlignment.center,
        children: [
          Picon(PiconsDuotone.cameraPlus, size: 40, color: Colors.grey[600]),
          const SizedBox(height: 8),
          Text('Add Photo', style: TextStyle(color: Colors.grey[600])),
        ],
      );
    }

    return Center(
      child: GestureDetector(
        onTap: _showImageSourceDialog,
        child: Container(
          width: 150,
          height: 150,
          decoration: BoxDecoration(
            color: Colors.grey[200],
            borderRadius: BorderRadius.circular(75),
            border: Border.all(color: Colors.grey[400]!, width: 2),
          ),
          child: imageWidget,
        ),
      ),
    );
  }

  /// Small pill showing whether a field/section is visible to the dog's owner
  /// in their app, or hidden (staff-only).
  Widget _visibilityBadge({required bool visibleToOwner}) {
    final color = visibleToOwner ? AppColors.success : AppColors.grey600;
    final icon = visibleToOwner ? PiconsDuotone.eye : PiconsDuotone.eyeSlash;
    final label = visibleToOwner ? 'Visible to owner' : 'Hidden from owner';
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
      decoration: BoxDecoration(
        color: color.withOpacity(0.12),
        borderRadius: BorderRadius.circular(12),
        border: Border.all(color: color.withOpacity(0.4)),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Picon(icon, size: 14, color: color),
          const SizedBox(width: 4),
          Text(
            label,
            style: TextStyle(
                fontSize: 11, fontWeight: FontWeight.w600, color: color),
          ),
        ],
      ),
    );
  }

  /// Section header with an optional owner-visibility badge. The badge is only
  /// shown to staff — owners only ever see their own (visible) fields, so the
  /// distinction is meaningless to them.
  /// The certificate control beside the vaccination date: what is on file,
  /// what has been picked but not yet saved, and the button to attach one.
  Widget _buildCertificateSection() {
    final latest = _certificates.isEmpty ? null : _certificates.first;
    final earlier = _certificates.length > 1 ? _certificates.length - 1 : 0;
    Widget body;
    if (_newCertificateBytes != null) {
      final name = _newCertificateName ?? 'certificate';
      final kb = (_newCertificateBytes!.length / 1024).round();
      body = ListTile(
        contentPadding: EdgeInsets.zero,
        dense: true,
        leading: Picon(
          name.toLowerCase().endsWith('.pdf')
              ? PiconsDuotone.filePdf
              : PiconsDuotone.fileImage,
          color: AppColors.primary,
        ),
        title: Text(name, maxLines: 1, overflow: TextOverflow.ellipsis),
        subtitle: Text('$kb KB · uploads when you save',
            style: const TextStyle(fontSize: 12)),
        trailing: IconButton(
          tooltip: 'Discard',
          icon: const Picon(PiconsDuotone.x),
          onPressed: () => setState(() {
            _newCertificateBytes = null;
            _newCertificateName = null;
          }),
        ),
      );
    } else if (_loadingCertificates) {
      body = const Padding(
        padding: EdgeInsets.symmetric(vertical: 8),
        child: Row(children: [
          SizedBox(
              width: 16,
              height: 16,
              child: CircularProgressIndicator(strokeWidth: 2)),
          SizedBox(width: 10),
          Text('Checking for a certificate…', style: TextStyle(fontSize: 13)),
        ]),
      );
    } else if (latest != null) {
      body = Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          VaccinationCertificateTile(
              certificate: latest, onTap: () => _openCertificate(latest)),
          if (earlier > 0)
            Text(
              'and $earlier earlier certificate${earlier == 1 ? '' : 's'} — see the profile',
              style: TextStyle(fontSize: 12, color: Colors.grey[600]),
            ),
        ],
      );
    } else {
      body = Padding(
        padding: const EdgeInsets.symmetric(vertical: 8),
        child: Text('No certificate on file',
            style: TextStyle(fontSize: 13, color: Colors.grey[600])),
      );
    }

    return InputDecorator(
      decoration: const InputDecoration(
        labelText: 'Vaccination certificate',
        prefixIcon: Picon(PiconsDuotone.certificate),
        helperText:
            'PDF or photo, up to 10 MB. Only you and the staff team can see it.',
        helperMaxLines: 2,
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          body,
          Align(
            alignment: Alignment.centerLeft,
            child: TextButton.icon(
              onPressed: _isSaving ? null : _pickCertificate,
              icon: const Picon(PiconsDuotone.paperclip, size: 18),
              label: Text(
                _newCertificateBytes != null
                    ? 'Choose a different file'
                    : (latest == null
                        ? 'Attach certificate'
                        : 'Attach a new certificate'),
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _sectionHeader(String title,
      {double fontSize = 18, bool? visibleToOwner}) {
    return Row(
      children: [
        Expanded(
          child: Text(
            title,
            style: TextStyle(fontSize: fontSize, fontWeight: FontWeight.bold),
          ),
        ),
        if (_isStaff && visibleToOwner != null) ...[
          const SizedBox(width: 8),
          _visibilityBadge(visibleToOwner: visibleToOwner),
        ],
      ],
    );
  }

  /// Explains the visibility badges. Staff-only.
  Widget _buildVisibilityLegend() {
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: AppColors.primary.withOpacity(0.1),
        borderRadius: BorderRadius.circular(8),
        border: Border.all(color: AppColors.primaryLight.withOpacity(0.4)),
      ),
      child: Row(
        children: [
          Picon(PiconsDuotone.eye, color: AppColors.primary, size: 20),
          const SizedBox(width: 8),
          Expanded(
            child: Text(
              'Badges show what the owner sees in their app. '
              'Fields marked “Hidden from owner” are staff-only.',
              style: TextStyle(color: AppColors.primary, fontSize: 13),
            ),
          ),
        ],
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: Text('Edit ${widget.dog.name}'),
        actions: [
          IconButton(
            tooltip: 'Save',
            icon: Picon(PiconsDuotone.floppyDisk),
            onPressed: _isSaving ? null : _saveDog,
          ),
        ],
      ),
      body: PageBody(
          child: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          _buildPhotoSection(),
          if (_isStaff) ...[
            const SizedBox(height: 20),
            _buildVisibilityLegend(),
          ],
          const SizedBox(height: 24),
          _sectionHeader('Basics', visibleToOwner: true),
          const SizedBox(height: 8),
          TextField(
            controller: _nameController,
            decoration: const InputDecoration(
              labelText: 'Name',
              prefixIcon: Picon(PiconsDuotone.pawPrint),
            ),
          ),
          const SizedBox(height: 16),
          _sectionHeader('Care Instructions', visibleToOwner: true),
          const SizedBox(height: 8),
          TextField(
            controller: _foodController,
            decoration: const InputDecoration(
              labelText: 'Food Instructions',
              hintText: 'e.g. 1 cup dry food twice a day',
              prefixIcon: Picon(PiconsDuotone.forkKnife),
            ),
            maxLines: 3,
          ),
          const SizedBox(height: 16),
          TextField(
            controller: _medicalController,
            decoration: const InputDecoration(
              labelText: 'Medical / Injuries',
              hintText: 'e.g. recovering from surgery, allergic to chicken',
              prefixIcon: Picon(PiconsDuotone.firstAid),
            ),
            maxLines: 3,
          ),
          const SizedBox(height: 16),
          TextField(
            controller: _vetController,
            onChanged: (_) {
              if (_blankDetails.isNotEmpty) setState(() {});
            },
            decoration: InputDecoration(
              labelText: 'Registered Vet',
              hintText: 'Practice name, address and phone number',
              prefixIcon: const Picon(PiconsDuotone.stethoscope),
              errorText: _detailError('registered_vet'),
            ),
            textCapitalization: TextCapitalization.words,
            maxLines: 3,
          ),
          if (_postcodeLookupEnabled)
            Align(
              alignment: Alignment.centerLeft,
              child: TextButton.icon(
                onPressed: _lookUpVetPostcode,
                icon: const Picon(PiconsDuotone.mapPin, size: 18),
                label: const Text('Look up postcode'),
              ),
            ),
          const SizedBox(height: 16),
          TextField(
            controller: _addressController,
            decoration: const InputDecoration(
              labelText: 'Address',
              hintText: 'Home address for pickups and drop-offs',
              prefixIcon: Picon(PiconsDuotone.mapPin),
            ),
            textCapitalization: TextCapitalization.words,
            maxLines: 3,
          ),
          if (_postcodeLookupEnabled)
            Align(
              alignment: Alignment.centerLeft,
              child: TextButton.icon(
                onPressed: _lookUpHomeAddressPostcode,
                icon: const Picon(PiconsDuotone.mapPin, size: 18),
                label: const Text('Look up postcode'),
              ),
            ),
          const SizedBox(height: 12),
          TextField(
            controller: _postcodeController,
            decoration: const InputDecoration(
              labelText: 'Postcode',
              hintText:
                  'e.g. SL7 2HE — used to place the dog on the pickup map',
              prefixIcon: Picon(PiconsDuotone.mapPin),
            ),
            textCapitalization: TextCapitalization.characters,
          ),
          const SizedBox(height: 16),
          AlternativeAddressesSection(
            dogId: widget.dog.id,
            initial: widget.dog.alternativeAddresses,
            dataService: _dataService,
            postcodeLookupEnabled: _postcodeLookupEnabled,
          ),
          const SizedBox(height: 16),
          TextField(
            controller: _accessController,
            decoration: const InputDecoration(
              labelText: 'Pickup Instructions',
              hintText: 'Keys, codes, gates, where this dog waits',
              prefixIcon: Picon(PiconsDuotone.key),
            ),
            maxLines: 4,
          ),
          const SizedBox(height: 16),
          TextField(
            controller: _contactNumberController,
            decoration: InputDecoration(
              labelText: 'Contact Number',
              hintText: 'Best number to reach you on daycare days',
              prefixIcon: const Picon(PiconsDuotone.phone),
              errorText: _contactErrorText(_contactNumberController),
            ),
            keyboardType: TextInputType.phone,
            onChanged: _showContactErrors ? (_) => setState(() {}) : null,
          ),
          const SizedBox(height: 16),
          TextField(
            controller: _emergencyContactController,
            decoration: InputDecoration(
              labelText: 'Emergency Contact Number',
              hintText:
                  "If we can't reach you — e.g. 07700 900123 (Sue, neighbour)",
              prefixIcon: const Picon(PiconsDuotone.firstAidKit),
              errorText: _contactErrorText(_emergencyContactController),
            ),
            keyboardType: TextInputType.phone,
            onChanged: _showContactErrors ? (_) => setState(() {}) : null,
          ),
          const SizedBox(height: 24),
          _sectionHeader('About', visibleToOwner: true),
          const SizedBox(height: 8),
          DropdownButtonFormField<DogSex?>(
            value: _selectedSex,
            decoration: const InputDecoration(
              labelText: 'Sex',
              prefixIcon: Picon(PiconsDuotone.dog),
            ),
            items: const [
              DropdownMenuItem(value: null, child: Text('Unknown')),
              DropdownMenuItem(value: DogSex.male, child: Text('Male')),
              DropdownMenuItem(value: DogSex.female, child: Text('Female')),
            ],
            onChanged: (value) => setState(() => _selectedSex = value),
          ),
          const SizedBox(height: 12),
          InkWell(
            onTap: () async {
              final now = DateTime.now();
              final picked = await showDatePicker(
                context: context,
                initialDate: _selectedDateOfBirth ??
                    DateTime(now.year - 2, now.month, now.day),
                firstDate: DateTime(now.year - 30),
                lastDate: now,
              );
              if (picked != null && mounted) {
                setState(() => _selectedDateOfBirth = picked);
              }
            },
            child: InputDecorator(
              decoration: InputDecoration(
                labelText: 'Date of birth',
                prefixIcon: const Picon(PiconsDuotone.cake),
                suffixIcon: _selectedDateOfBirth == null
                    ? null
                    : IconButton(
                        tooltip: 'Clear',
                        icon: const Picon(PiconsDuotone.x),
                        onPressed: () =>
                            setState(() => _selectedDateOfBirth = null),
                      ),
              ),
              child: Text(
                _selectedDateOfBirth == null
                    ? 'Not set'
                    : '${_selectedDateOfBirth!.day.toString().padLeft(2, '0')}/${_selectedDateOfBirth!.month.toString().padLeft(2, '0')}/${_selectedDateOfBirth!.year}',
              ),
            ),
          ),
          const SizedBox(height: 12),
          InkWell(
            onTap: () async {
              final now = DateTime.now();
              final picked = await showDatePicker(
                context: context,
                initialDate: _selectedLastVaccination ?? now,
                firstDate: DateTime(now.year - 20),
                lastDate: now,
              );
              if (picked != null && mounted) {
                setState(() => _selectedLastVaccination = picked);
              }
            },
            child: InputDecorator(
              decoration: InputDecoration(
                labelText: 'Last vaccination date',
                prefixIcon: const Picon(PiconsDuotone.syringe),
                suffixIcon: _selectedLastVaccination == null
                    ? null
                    : IconButton(
                        tooltip: 'Clear',
                        icon: const Picon(PiconsDuotone.x),
                        onPressed: () =>
                            setState(() => _selectedLastVaccination = null),
                      ),
              ),
              child: Text(
                _selectedLastVaccination == null
                    ? 'Not set'
                    : '${_selectedLastVaccination!.day.toString().padLeft(2, '0')}/${_selectedLastVaccination!.month.toString().padLeft(2, '0')}/${_selectedLastVaccination!.year}',
              ),
            ),
          ),
          const SizedBox(height: 12),
          _buildCertificateSection(),
          const SizedBox(height: 12),
          OptionalDateField(
            label: 'Last flea treatment',
            icon: PiconsDuotone.bug,
            value: _lastFleaTreatment,
            onChanged: (date) => setState(() => _lastFleaTreatment = date),
            errorText: _detailError('last_flea_treatment_date'),
          ),
          const SizedBox(height: 12),
          OptionalDateField(
            label: 'Last worm treatment',
            icon: PiconsDuotone.pill,
            value: _lastWormTreatment,
            onChanged: (date) => setState(() => _lastWormTreatment = date),
            errorText: _detailError('last_worm_treatment_date'),
          ),
          const SizedBox(height: 8),
          const SizedBox(height: 12),
          TextFormField(
            controller: _enrichmentController,
            onChanged: (_) {
              if (_blankDetails.isNotEmpty) setState(() {});
            },
            decoration: InputDecoration(
              labelText: 'Enrichment (licence 7.1)',
              hintText:
                  'What they enjoy and need — grooming, socialisation and play',
              prefixIcon: const Picon(PiconsDuotone.handHeart),
              errorText: _detailError('enrichment_plan'),
            ),
            maxLines: 3,
          ),
          const SizedBox(height: 16),
          ConsentAnswersField(
            intro: _isStaff
                ? 'Does the owner consent to ${widget.dog.name}…'
                : 'Do you consent to ${widget.dog.name}…',
            answers: _consents,
            onChanged: (answers) => setState(() => _consents = answers),
            showMissing: _blankDetails.contains('consents'),
          ),
          SwitchListTile.adaptive(
            contentPadding: EdgeInsets.zero,
            title: const Text('Spayed / Neutered'),
            subtitle: Text(
              _isStaff
                  ? 'Only staff can change this.'
                  : 'View only — ask a staff member to update.',
              style: const TextStyle(fontSize: 12),
            ),
            secondary: const Picon(PiconsDuotone.heart),
            value: _isSpayed,
            onChanged: _isStaff ? (v) => setState(() => _isSpayed = v) : null,
          ),
          if (_canManagePayments) ...[
            const SizedBox(height: 24),
            _sectionHeader('Billing', fontSize: 16, visibleToOwner: false),
            const SizedBox(height: 4),
            Text(
              'Daycare is normally priced by how many days a week the dog is booked in. '
              'Enter a rate here to charge this dog a fixed amount per day instead; '
              'leave blank for the standard tier.',
              style: TextStyle(fontSize: 13, color: Colors.grey[600]),
            ),
            const SizedBox(height: 12),
            TextField(
              controller: _dailyRateController,
              keyboardType:
                  const TextInputType.numberWithOptions(decimal: true),
              decoration: const InputDecoration(
                labelText: 'Daily rate override',
                prefixText: '£',
                hintText: 'Standard tier',
                prefixIcon: Picon(PiconsDuotone.currencyGbp),
              ),
            ),
          ],
          if (_isStaff) ...[
            const SizedBox(height: 24),
            _sectionHeader('Staff Notes', fontSize: 16, visibleToOwner: false),
            const SizedBox(height: 4),
            Text(
              'Van placement and handling notes. The owner never sees these.',
              style: TextStyle(fontSize: 13, color: Colors.grey[600]),
            ),
            const SizedBox(height: 12),
            TextField(
              controller: _vanPlacementController,
              decoration: const InputDecoration(
                labelText: 'Van Placement',
                hintText: 'Where the dog sits in the van, who with',
                prefixIcon: Picon(PiconsDuotone.van),
              ),
              maxLines: 3,
            ),
            const SizedBox(height: 16),
            TextField(
              controller: _generalNotesController,
              decoration: const InputDecoration(
                labelText: 'Notes',
                hintText: 'General behaviour and handling notes',
                prefixIcon: Picon(PiconsDuotone.notePencil),
              ),
              maxLines: 4,
            ),
            const SizedBox(height: 24),
            _sectionHeader('Transport defaults',
                fontSize: 16, visibleToOwner: false),
            const SizedBox(height: 4),
            Text(
              'Who usually handles drop-off and pick-up for this dog? Staff-only; per-day exceptions can be set on each assignment.',
              style: TextStyle(fontSize: 13, color: Colors.grey[600]),
            ),
            const SizedBox(height: 12),
            TransportDefaultRow(
              label: 'Drop-off (morning)',
              ownerSelected: _ownerBringsDefault,
              time: _ownerBringsDefaultTime,
              initialTimeIfUnset: const TimeOfDay(hour: 8, minute: 0),
              onOwnerChanged: (value) => setState(() {
                _ownerBringsDefault = value;
                if (!value) _ownerBringsDefaultTime = null;
              }),
              onTimeChanged: (t) => setState(() => _ownerBringsDefaultTime = t),
              onTimeCleared: () =>
                  setState(() => _ownerBringsDefaultTime = null),
            ),
            const SizedBox(height: 12),
            TransportDefaultRow(
              label: 'Pick-up (evening)',
              ownerSelected: _ownerCollectsDefault,
              time: _ownerCollectsDefaultTime,
              initialTimeIfUnset: const TimeOfDay(hour: 17, minute: 0),
              onOwnerChanged: (value) => setState(() {
                _ownerCollectsDefault = value;
                if (!value) _ownerCollectsDefaultTime = null;
              }),
              onTimeChanged: (t) =>
                  setState(() => _ownerCollectsDefaultTime = t),
              onTimeCleared: () =>
                  setState(() => _ownerCollectsDefaultTime = null),
            ),
            const SizedBox(height: 24),
            _sectionHeader('Pickup & Drop-off',
                fontSize: 16, visibleToOwner: false),
            const SizedBox(height: 12),
            Container(
              padding: const EdgeInsets.all(12),
              decoration: BoxDecoration(
                color: AppColors.primary.withOpacity(0.1),
                borderRadius: BorderRadius.circular(8),
                border:
                    Border.all(color: AppColors.primaryLight.withOpacity(0.4)),
              ),
              child: Row(
                children: [
                  Picon(PiconsDuotone.clock,
                      color: AppColors.primary, size: 20),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      'All dogs aim to be picked up from 08:00 to 09:30',
                      style: TextStyle(color: AppColors.primary, fontSize: 13),
                    ),
                  ),
                ],
              ),
            ),
            const SizedBox(height: 16),
            const Text(
              'Preferred drop-off time:',
              style: TextStyle(fontSize: 14, color: Colors.grey),
            ),
            const SizedBox(height: 8),
            Wrap(
              spacing: 8,
              children: DropoffTime.values.map((time) {
                final isSelected = _selectedDropoffTime == time;
                return ChoiceChip(
                  label: Text(time.displayName),
                  selected: isSelected,
                  onSelected: (selected) {
                    setState(() {
                      _selectedDropoffTime = selected ? time : null;
                    });
                  },
                  avatar: isSelected
                      ? Picon(PiconsFill.checkCircle, size: 18)
                      : null,
                  backgroundColor: Colors.grey[200],
                  selectedColor: AppColors.primaryLight.withOpacity(0.2),
                );
              }).toList(),
            ),
            const SizedBox(height: 24),
            _sectionHeader('Schedule Frequency',
                fontSize: 16, visibleToOwner: true),
            const SizedBox(height: 8),
            const Text(
              'How often does this dog attend?',
              style: TextStyle(fontSize: 14, color: Colors.grey),
            ),
            const SizedBox(height: 8),
            Wrap(
              spacing: 8,
              children: ScheduleType.values.map((type) {
                final isSelected = _selectedScheduleType == type;
                return ChoiceChip(
                  label: Text(type.displayName),
                  selected: isSelected,
                  onSelected: (selected) {
                    if (selected) {
                      setState(() {
                        _selectedScheduleType = type;
                        if (type == ScheduleType.adHoc) {
                          _selectedDays.clear();
                        }
                      });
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
            if (_selectedScheduleType == ScheduleType.adHoc) ...[
              const SizedBox(height: 12),
              Container(
                padding: const EdgeInsets.all(12),
                decoration: BoxDecoration(
                  color: Colors.orange.withOpacity(0.1),
                  borderRadius: BorderRadius.circular(8),
                  border: Border.all(color: Colors.orange.withOpacity(0.4)),
                ),
                child: Row(
                  children: [
                    Picon(PiconsDuotone.info,
                        color: Colors.orange[700], size: 20),
                    const SizedBox(width: 8),
                    Expanded(
                      child: Text(
                        'Ad hoc dogs can be assigned to any day by staff.',
                        style:
                            TextStyle(color: Colors.orange[700], fontSize: 13),
                      ),
                    ),
                  ],
                ),
              ),
            ],
            if (_selectedScheduleType != ScheduleType.adHoc) ...[
              const SizedBox(height: 24),
              _sectionHeader('Daycare Schedule',
                  fontSize: 16, visibleToOwner: true),
              const SizedBox(height: 12),
              const Text(
                'Choose at least one day for a weekly or '
                'fortnightly schedule:',
                style: TextStyle(fontSize: 14, color: Colors.grey),
              ),
              const SizedBox(height: 12),
              Wrap(
                spacing: 8,
                runSpacing: 8,
                children: Weekday.values.map((day) {
                  final isSelected = _selectedDays.contains(day);
                  return FilterChip(
                    label: Text(day.displayName),
                    selected: isSelected,
                    onSelected: (selected) {
                      setState(() {
                        if (selected) {
                          _selectedDays.add(day);
                        } else {
                          _selectedDays.remove(day);
                        }
                      });
                    },
                    avatar: isSelected
                        ? Picon(PiconsFill.checkCircle, size: 18)
                        : null,
                    backgroundColor: Colors.grey[200],
                    selectedColor: AppColors.primaryLight.withOpacity(0.2),
                  );
                }).toList(),
              ),
              if (_selectedScheduleType == ScheduleType.fortnightly) ...[
                const SizedBox(height: 16),
                FortnightlyStartWeekField(
                  value: _fortnightlyStartDate,
                  onChanged: (date) =>
                      setState(() => _fortnightlyStartDate = date),
                ),
              ],
            ],
          ],
          const SizedBox(height: 32),
        ],
      )),
    );
  }
}
