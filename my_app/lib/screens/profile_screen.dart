import 'dart:typed_data';
import 'package:flutter/material.dart';
import 'package:picons/picons.dart';
import 'package:image_picker/image_picker.dart';
import 'package:cached_network_image/cached_network_image.dart';
import '../constants/app_colors.dart';
import '../constants/pickup_map.dart';
import '../models/user_profile.dart';
import '../services/data_service.dart';
import '../services/service_locator.dart';
import '../services/auth_service.dart';
import '../services/biometric_service.dart';
import '../services/no_connection_exception.dart';
import '../services/notification_service.dart';
import '../services/theme_service.dart';
import '../widgets/app_sheets.dart';
import '../widgets/grouped_section.dart';

import 'login_screen.dart';
import 'home_screen.dart';
import 'change_password_screen.dart';
import 'change_email_screen.dart';
import '../widgets/page_body.dart';

class ProfileScreen extends StatefulWidget {
  const ProfileScreen({super.key});

  @override
  State<ProfileScreen> createState() => _ProfileScreenState();
}

class _ProfileScreenState extends State<ProfileScreen> {
  final DataService _dataService = getIt<DataService>();
  final AuthService _authService = AuthService();
  final ImagePicker _picker = ImagePicker();
  bool _isLoading = true;
  bool _isSaving = false;
  bool _isUploadingPhoto = false;
  UserProfile? _profile;
  String? _error;

  List<Account> _accounts = const [];
  int? _activeAccountId;

  final _firstNameController = TextEditingController();
  final _lastNameController = TextEditingController();
  final _phoneController = TextEditingController();

  // Notification preferences
  bool _notifyFeed = true;
  bool _notifyTraffic = true;
  bool _notifyBookings = true;
  bool _notifyDogUpdates = true;
  bool _notifyMessages = true;
  bool _notifySchedule = true;

  // Staff identity colour ('#RRGGBB', '' = automatic palette colour).
  String _staffColor = '';
  bool _savingStaffColor = false;

  // App lock (biometrics). Availability is device-level, so it's resolved
  // separately from the profile; the row is hidden entirely on a device with
  // no screen lock set up, where there'd be nothing to authenticate against.
  final BiometricService _biometrics = getIt<BiometricService>();
  bool _appLockAvailable = false;
  bool _appLockBusy = false;
  String _appLockLabel = 'App Lock';

  @override
  void initState() {
    super.initState();
    _loadProfile();
    _loadAppLockState();
  }

  Future<void> _loadAppLockState() async {
    final available = await _biometrics.isAvailable();
    if (!available) return; // Leave the row hidden.

    // Name the strongest enrolled biometric so the row reads the way the OS
    // does ("Face ID" on an iPhone, "Fingerprint" on most Androids).
    final kinds = await _biometrics.availableBiometrics();
    final label = kinds.contains(BiometricType.face)
        ? 'Face ID'
        : kinds.contains(BiometricType.fingerprint) ||
                kinds.contains(BiometricType.strong)
            ? 'Fingerprint'
            : 'App Lock';

    if (!mounted) return;
    setState(() {
      _appLockAvailable = true;
      _appLockLabel = label;
    });
  }

  Future<void> _setAppLock(bool value) async {
    if (_appLockBusy) return;
    setState(() => _appLockBusy = true);

    final ok = await _biometrics.setEnabled(value);

    if (!mounted) return;
    setState(() => _appLockBusy = false);
    if (!ok) {
      // The prompt was cancelled or failed — the switch stays where it was.
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('Couldn\'t verify it\'s you.')),
      );
    }
  }

  @override
  void dispose() {
    _firstNameController.dispose();
    _lastNameController.dispose();
    _phoneController.dispose();
    super.dispose();
  }

  Future<void> _loadProfile() async {
    try {
      final profile = await _dataService.getProfile();
      // Make sure the active session is recorded in the device's account
      // list (idempotent — refreshes name/avatar each time profile loads).
      if (profile.userId != null) {
        await _authService.upsertActiveAccount(
          userId: profile.userId!,
          username: profile.username,
          email: profile.email,
          displayName: profile.firstName,
          profilePhotoUrl: profile.profilePhotoUrl,
        );
      }
      final accounts = await _authService.getAccounts();
      final activeId = await _authService.getActiveAccountId();
      if (!mounted) return;
      setState(() {
        _profile = profile;
        _firstNameController.text = profile.firstName ?? '';
        _lastNameController.text = profile.lastName ?? '';
        _phoneController.text = profile.phoneNumber ?? '';
        _notifyFeed = profile.notifyFeed;
        _notifyTraffic = profile.notifyTraffic;
        _notifyBookings = profile.notifyBookings;
        _notifyDogUpdates = profile.notifyDogUpdates;
        _notifyMessages = profile.notifyMessages;
        _notifySchedule = profile.notifySchedule;
        _staffColor = profile.staffColor;
        _accounts = accounts;
        _activeAccountId = activeId;
        _isLoading = false;
      });
    } catch (e) {
      if (mounted) {
        setState(() {
          _error = e.toString();
          _isLoading = false;
        });
      }
    }
  }

  /// Convert a palette colour to the '#RRGGBB' form the API stores.
  static String _hexFor(Color color) {
    final rgb = color.toARGB32() & 0xFFFFFF;
    return '#${rgb.toRadixString(16).padLeft(6, '0').toUpperCase()}';
  }

  Future<void> _setStaffColor(String hex) async {
    if (_savingStaffColor || hex == _staffColor) return;
    final previous = _staffColor;
    setState(() {
      _staffColor = hex;
      _savingStaffColor = true;
    });
    try {
      await _dataService.updateStaffColor(hex);
    } catch (e) {
      if (mounted) {
        setState(() => _staffColor = previous);
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Failed to save colour: $e'), backgroundColor: AppColors.error),
        );
      }
    } finally {
      if (mounted) setState(() => _savingStaffColor = false);
    }
  }

  /// Staff-only picker for the colour that identifies this member across the
  /// dashboard, day board and pickup map. "Auto" restores the palette slot.
  Widget _buildStaffColorPicker() {
    final selected = parseStaffColorHex(_staffColor);
    return Padding(
      padding: const EdgeInsets.all(16),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            'Used for your pins on the map, your day board column and your dashboard card.',
            style: TextStyle(
              fontSize: 13,
              color: Theme.of(context).colorScheme.onSurfaceVariant,
            ),
          ),
          const SizedBox(height: 12),
          Wrap(
            spacing: 10,
            runSpacing: 10,
            children: [
              for (final color in kStaffPalette)
                InkWell(
                  onTap: () => _setStaffColor(_hexFor(color)),
                  customBorder: const CircleBorder(),
                  child: Container(
                    width: 36,
                    height: 36,
                    decoration: BoxDecoration(
                      color: color,
                      shape: BoxShape.circle,
                      border: selected == color
                          ? Border.all(color: Theme.of(context).colorScheme.onSurface, width: 3)
                          : null,
                    ),
                    child: selected == color
                        ? const Icon(Icons.check, color: Colors.white, size: 20)
                        : null,
                  ),
                ),
              ActionChip(
                label: const Text('Auto'),
                avatar: _staffColor.isEmpty
                    ? const Icon(Icons.check, size: 16)
                    : null,
                onPressed: () => _setStaffColor(''),
              ),
            ],
          ),
        ],
      ),
    );
  }

  Future<void> _switchAccount(Account account) async {
    if (account.userId == _activeAccountId) return;
    final next = await _authService.switchAccount(account.userId);
    if (next == null) return;
    // Re-register the device token so pushes target the now-active account
    // immediately (the backend keeps one owner per token).
    await NotificationService().updateToken();
    if (!mounted) return;
    Navigator.of(context).pushAndRemoveUntil(
      MaterialPageRoute(builder: (_) => const HomeScreen()),
      (route) => false,
    );
  }

  Future<void> _changeEmail() async {
    final current = _profile?.email ?? '';
    final changed = await Navigator.of(context).push<bool>(
      MaterialPageRoute(builder: (_) => ChangeEmailScreen(currentEmail: current)),
    );
    if (changed == true && mounted) {
      // Reloading re-records the account in the device switcher under the
      // new address.
      await _loadProfile();
    }
  }

  Future<void> _addAccount() async {
    await Navigator.of(context).push(
      MaterialPageRoute(builder: (_) => const LoginScreen(addingAccount: true)),
    );
  }

  Future<void> _saveProfile() async {
    if (_profile == null) return;

    setState(() {
      _isSaving = true;
    });

    try {
      final updatedProfile = UserProfile(
        username: _profile!.username,
        email: _profile!.email,
        firstName: _firstNameController.text,
        lastName: _lastNameController.text,
        // The dog profile now owns the pickup address and instructions;
        // round-trip the stored address so saving here never wipes what older
        // app builds use.
        address: _profile!.address,
        phoneNumber: _profile!.isStaff ? _phoneController.text : _profile!.phoneNumber,
        notifyFeed: _notifyFeed,
        notifyTraffic: _notifyTraffic,
        notifyBookings: _notifyBookings,
        notifyDogUpdates: _notifyDogUpdates,
        notifyMessages: _notifyMessages,
        notifySchedule: _notifySchedule,
      );

      await _dataService.updateProfile(updatedProfile);

      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('Profile updated successfully')),
        );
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
        await _uploadProfilePhoto(bytes, image.name);
      }
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Failed to pick image: $e')),
        );
      }
    }
  }

  Future<void> _uploadProfilePhoto(Uint8List imageBytes, String imageName) async {
    setState(() {
      _isUploadingPhoto = true;
    });

    try {
      final updatedProfile = await _dataService.uploadProfilePhoto(imageBytes, imageName);
      if (!mounted) return;
      setState(() {
        _profile = updatedProfile;
      });
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('Profile photo updated')),
        );
      }
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Failed to upload photo: $e')),
        );
      }
    } finally {
      if (mounted) {
        setState(() {
          _isUploadingPhoto = false;
        });
      }
    }
  }

  Future<void> _deleteProfilePhoto() async {
    setState(() {
      _isUploadingPhoto = true;
    });

    try {
      final updatedProfile = await _dataService.deleteProfilePhoto();
      if (!mounted) return;
      setState(() {
        _profile = updatedProfile;
      });
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('Profile photo removed')),
        );
      }
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('Failed to remove photo: $e')),
        );
      }
    } finally {
      if (mounted) {
        setState(() {
          _isUploadingPhoto = false;
        });
      }
    }
  }

  Future<void> _showPhotoOptions() async {
    final choice = await showAppActionSheet<String>(
      context,
      title: 'Profile Photo',
      actions: [
        const AppSheetAction(label: 'Take Photo', value: 'camera'),
        const AppSheetAction(label: 'Choose from Gallery', value: 'gallery'),
        if (_profile?.profilePhotoUrl != null)
          const AppSheetAction(
              label: 'Remove Photo', value: 'remove', isDestructive: true),
      ],
    );
    if (!mounted || choice == null) return;
    switch (choice) {
      case 'camera':
        _pickImage(ImageSource.camera);
      case 'gallery':
        _pickImage(ImageSource.gallery);
      case 'remove':
        _deleteProfilePhoto();
    }
  }

  Future<void> _logout() async {
    // Stop this device receiving the signed-out user's notifications.
    // Must happen before logout() while their auth token is still active.
    await NotificationService().deregisterToken();
    final next = await _authService.logout();
    if (next != null) {
      // Another account is now active — point pushes at it straight away.
      await NotificationService().updateToken();
    }
    if (!mounted) return;
    if (next != null) {
      // Another account is now active — stay in the app.
      Navigator.of(context).pushAndRemoveUntil(
        MaterialPageRoute(builder: (_) => const HomeScreen()),
        (route) => false,
      );
    } else {
      // Fully signed out — the login screen must not sit behind a lock screen.
      _biometrics.resetForSignOut();
      Navigator.of(context).pushAndRemoveUntil(
        MaterialPageRoute(builder: (_) => const LoginScreen()),
        (route) => false,
      );
    }
  }

  Future<void> _showDeleteAccountDialog() async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Row(
          children: [
            Picon(PiconsDuotone.warning, color: Colors.red, size: 28),
            SizedBox(width: 8),
            Expanded(child: Text('Delete Account')),
          ],
        ),
        content: const Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              'This action is permanent and cannot be undone.',
              style: TextStyle(fontWeight: FontWeight.bold),
            ),
            SizedBox(height: 16),
            Text('Deleting your account will:'),
            SizedBox(height: 8),
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text('  \u2022  '),
                Expanded(child: Text('Remove all your personal information')),
              ],
            ),
            SizedBox(height: 4),
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text('  \u2022  '),
                Expanded(child: Text('Delete your booking and request history')),
              ],
            ),
            SizedBox(height: 4),
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text('  \u2022  '),
                Expanded(child: Text('Remove your feed posts and comments')),
              ],
            ),
            SizedBox(height: 4),
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text('  \u2022  '),
                Expanded(child: Text('Log you out of the app permanently')),
              ],
            ),
            SizedBox(height: 16),
            Text(
              'Your dogs will NOT be deleted and can still be managed by staff.',
              style: TextStyle(fontWeight: FontWeight.bold, color: Colors.green),
            ),
          ],
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context, false),
            child: const Text('Cancel'),
          ),
          TextButton(
            onPressed: () => Navigator.pop(context, true),
            style: TextButton.styleFrom(foregroundColor: Colors.red),
            child: const Text('Continue'),
          ),
        ],
      ),
    );

    if (confirmed != true || !mounted) return;

    // Second step: ask for password confirmation
    final passwordController = TextEditingController();
    bool isDeleting = false;
    bool obscurePassword = true;

    final passwordConfirmed = await showDialog<bool>(
      context: context,
      barrierDismissible: false,
      builder: (context) => StatefulBuilder(
        builder: (context, setDialogState) => AlertDialog(
          title: const Text('Confirm with Password'),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Text('Enter your password to permanently delete your account.'),
              const SizedBox(height: 16),
              TextField(
                controller: passwordController,
                obscureText: obscurePassword,
                enabled: !isDeleting,
                decoration: InputDecoration(
                  labelText: 'Password',
                  prefixIcon: Picon(PiconsDuotone.lock),
                  suffixIcon: IconButton(
                    tooltip: obscurePassword ? 'Show password' : 'Hide password',
                    icon: Picon(
                      obscurePassword ? PiconsDuotone.eye : PiconsDuotone.eyeSlash,
                    ),
                    onPressed: () => setDialogState(() => obscurePassword = !obscurePassword),
                  ),
                ),
              ),
            ],
          ),
          actions: [
            TextButton(
              onPressed: isDeleting ? null : () => Navigator.pop(context, false),
              child: const Text('Cancel'),
            ),
            ElevatedButton(
              onPressed: isDeleting
                  ? null
                  : () async {
                      if (passwordController.text.isEmpty) return;
                      setDialogState(() => isDeleting = true);
                      String? error;
                      try {
                        error = await _authService.deleteAccount(passwordController.text);
                      } catch (e) {
                        // deleteAccount rethrows NoConnectionException on any
                        // timeout. Without this the dialog stays spinning with
                        // both buttons disabled behind barrierDismissible:false
                        // — on iOS the only way out is force-quitting the app.
                        error = NoConnectionException.isNetworkError(e)
                            ? "Couldn't reach the server. Check your connection and try again."
                            : 'Something went wrong. Please try again.';
                      }
                      if (error != null) {
                        setDialogState(() => isDeleting = false);
                        if (context.mounted) {
                          ScaffoldMessenger.of(context).showSnackBar(
                            SnackBar(content: Text(error)),
                          );
                        }
                      } else {
                        if (context.mounted) Navigator.pop(context, true);
                      }
                    },
              style: ElevatedButton.styleFrom(
                backgroundColor: Colors.red,
                foregroundColor: Colors.white,
              ),
              child: isDeleting
                  ? const SizedBox(
                      width: 20,
                      height: 20,
                      child: CircularProgressIndicator(color: Colors.white, strokeWidth: 2),
                    )
                  : const Text('Delete My Account'),
            ),
          ],
        ),
      ),
    );

    passwordController.dispose();

    if (passwordConfirmed == true && mounted) {
      // After deletion, AuthService.deleteAccount() has already signed out
      // the active account. If another account remains, drop into it.
      final stillSignedIn = (await _authService.getToken()) != null;
      if (!mounted) return;
      Navigator.of(context).pushAndRemoveUntil(
        MaterialPageRoute(
          builder: (_) => stillSignedIn ? const HomeScreen() : const LoginScreen(),
        ),
        (route) => false,
      );
    }
  }

  Widget _buildThemeSelector() {
    final themeService = ThemeService();
    return SegmentedButton<ThemeMode>(
      segments: const [
        ButtonSegment(
          value: ThemeMode.light,
          icon: Picon(PiconsDuotone.sun),
          label: Text('Light'),
        ),
        ButtonSegment(
          value: ThemeMode.system,
          icon: Picon(PiconsDuotone.monitor),
          label: Text('System'),
        ),
        ButtonSegment(
          value: ThemeMode.dark,
          icon: Picon(PiconsDuotone.moon),
          label: Text('Dark'),
        ),
      ],
      selected: {themeService.themeMode},
      showSelectedIcon: false,
      onSelectionChanged: (selected) {
        themeService.setThemeMode(selected.first);
      },
    );
  }

  Widget _buildProfilePhoto() {
    final photoUrl = _profile?.profilePhotoUrl;

    return Center(
      child: GestureDetector(
        onTap: _isUploadingPhoto ? null : _showPhotoOptions,
        child: Stack(
          children: [
            CircleAvatar(
              radius: 56,
              backgroundColor: Colors.grey[300],
              backgroundImage: photoUrl != null
                  ? CachedNetworkImageProvider(photoUrl)
                  : null,
              child: photoUrl == null
                  ? Picon(PiconsDuotone.user, size: 56, color: Colors.grey[600])
                  : null,
            ),
            if (_isUploadingPhoto)
              Positioned.fill(
                child: CircleAvatar(
                  radius: 56,
                  backgroundColor: Colors.black38,
                  child: const CircularProgressIndicator(color: Colors.white),
                ),
              )
            else
              Positioned(
                bottom: 0,
                right: 0,
                child: Container(
                  padding: const EdgeInsets.all(6),
                  decoration: BoxDecoration(
                    color: Theme.of(context).primaryColor,
                    shape: BoxShape.circle,
                    border: Border.all(color: Colors.white, width: 2),
                  ),
                  child: const Picon(PiconsDuotone.camera, size: 18, color: Colors.white),
                ),
              ),
          ],
        ),
      ),
    );
  }

  List<Widget> _buildAccountTiles() {
    if (_accounts.isEmpty) return const [];
    return _accounts.map((a) {
      final isActive = a.userId == _activeAccountId;
      final label = (a.displayName?.isNotEmpty ?? false) ? a.displayName! : a.username;
      return ListTile(
        leading: CircleAvatar(
          backgroundImage: (a.profilePhotoUrl != null && a.profilePhotoUrl!.isNotEmpty)
              ? CachedNetworkImageProvider(a.profilePhotoUrl!)
              : null,
          child: (a.profilePhotoUrl == null || a.profilePhotoUrl!.isEmpty)
              ? Text(label.isNotEmpty ? label[0].toUpperCase() : '?')
              : null,
        ),
        title: Text(label),
        subtitle: Text(a.email),
        trailing: isActive
            ? Picon(PiconsDuotone.checkCircle,
                color: Theme.of(context).primaryColor)
            : null,
        onTap: isActive ? null : () => _switchAccount(a),
      );
    }).toList();
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('My Profile'),
        actions: [
          TextButton(
            onPressed: (_isLoading || _isSaving) ? null : _saveProfile,
            child: Text(_isSaving ? 'Saving…' : 'Save'),
          ),
        ],
      ),
      body: PageBody(child: _isLoading
          ? const Center(child: CircularProgressIndicator())
          : _error != null
              ? Center(child: Text('Error: $_error'))
              : ListView(
                  padding: const EdgeInsets.symmetric(vertical: 16),
                  children: [
                    _buildProfilePhoto(),
                    const SizedBox(height: 12),
                    Center(
                      child: Text(
                        _profile!.username,
                        style: Theme.of(context).textTheme.titleMedium,
                      ),
                    ),
                    Center(
                      child: Text(
                        _profile!.email,
                        style: Theme.of(context).textTheme.bodySmall?.copyWith(
                              color: Theme.of(context).colorScheme.onSurfaceVariant,
                            ),
                      ),
                    ),
                    const SizedBox(height: 8),
                    GroupedSection(
                      header: 'Details',
                      children: [
                        Padding(
                          padding: const EdgeInsets.all(16),
                          child: Column(
                            children: [
                              TextField(
                                controller: _firstNameController,
                                decoration: const InputDecoration(
                                  labelText: 'First Name',
                                  prefixIcon: Picon(PiconsDuotone.identificationCard),
                                ),
                                textCapitalization: TextCapitalization.words,
                              ),
                              const SizedBox(height: 12),
                              TextField(
                                controller: _lastNameController,
                                decoration: const InputDecoration(
                                  labelText: 'Last Name',
                                  prefixIcon: Picon(PiconsDuotone.identificationCard),
                                ),
                                textCapitalization: TextCapitalization.words,
                              ),
                              // Clients' numbers live on their dogs (contact
                              // and emergency numbers); a staff member's own
                              // number is still theirs to keep here.
                              if (_profile!.isStaff) ...[
                                const SizedBox(height: 12),
                                TextField(
                                  controller: _phoneController,
                                  decoration: const InputDecoration(
                                    labelText: 'Phone Number',
                                    prefixIcon: Picon(PiconsDuotone.phone),
                                  ),
                                  keyboardType: TextInputType.phone,
                                ),
                              ],
                            ],
                          ),
                        ),
                        // Email is the sign-in address, so it changes on its own
                        // screen with a password check rather than with Save.
                        ListTile(
                          leading: const Picon(PiconsDuotone.envelope),
                          title: const Text('Email Address'),
                          subtitle: Text(_profile!.email),
                          trailing: Picon(
                            PiconsDuotone.caretRight,
                            size: 16,
                            color: Theme.of(context).colorScheme.onSurfaceVariant,
                          ),
                          onTap: _changeEmail,
                        ),
                        if (!_profile!.isStaff)
                          ListTile(
                            leading: const Picon(PiconsDuotone.key),
                            title: const Text('Pickup instructions'),
                            subtitle: const Text(
                              'Keys, gates and where each dog waits are on the dog\'s profile, so two dogs at one address can differ.',
                            ),
                          ),
                      ],
                    ),
                    GroupedSection(
                      header: 'Accounts',
                      children: [
                        ..._buildAccountTiles(),
                        ListTile(
                          leading: const Picon(PiconsDuotone.userPlus),
                          title: const Text('Add another account'),
                          onTap: _addAccount,
                        ),
                      ],
                    ),
                    GroupedSection(
                      header: 'Notifications',
                      children: [
                        SwitchListTile.adaptive(
                          title: const Text('Feed Activity'),
                          subtitle: const Text('New posts and comments'),
                          secondary: Picon(PiconsDuotone.rss),
                          value: _notifyFeed,
                          onChanged: (val) => setState(() => _notifyFeed = val),
                        ),
                        SwitchListTile.adaptive(
                          title: const Text('Messages'),
                          subtitle: Text(_profile!.isStaff
                              ? 'New client messages and replies'
                              : 'Replies from the Paws 4 Thought team'),
                          secondary: Picon(PiconsDuotone.chatCircle),
                          value: _notifyMessages,
                          onChanged: (val) => setState(() => _notifyMessages = val),
                        ),
                        if (_profile!.isStaff)
                          SwitchListTile.adaptive(
                            title: const Text('Schedule Changes'),
                            subtitle: const Text("Tomorrow's changes at 6pm, and late changes as they happen"),
                            secondary: Picon(PiconsDuotone.arrowsLeftRight),
                            value: _notifySchedule,
                            onChanged: (val) => setState(() => _notifySchedule = val),
                          ),
                        if (!_profile!.isStaff) ...[
                          SwitchListTile.adaptive(
                            title: const Text('Traffic Alerts'),
                            subtitle: const Text('Pickup and drop-off delay alerts'),
                            secondary: Picon(PiconsDuotone.path),
                            value: _notifyTraffic,
                            onChanged: (val) => setState(() => _notifyTraffic = val),
                          ),
                          SwitchListTile.adaptive(
                            title: const Text('Booking Updates'),
                            subtitle: const Text('Date changes, boarding and day reminders'),
                            secondary: Picon(PiconsDuotone.calendar),
                            value: _notifyBookings,
                            onChanged: (val) => setState(() => _notifyBookings = val),
                          ),
                          SwitchListTile.adaptive(
                            title: const Text('Dog Updates'),
                            subtitle: const Text('Picked up, at daycare, dropped off'),
                            secondary: Picon(PiconsDuotone.pawPrint),
                            value: _notifyDogUpdates,
                            onChanged: (val) => setState(() => _notifyDogUpdates = val),
                          ),
                        ],
                      ],
                    ),
                    GroupedSection(
                      header: 'Appearance',
                      children: [
                        Padding(
                          padding: const EdgeInsets.all(16),
                          child: Center(child: _buildThemeSelector()),
                        ),
                      ],
                    ),
                    if (_profile!.isStaff)
                      GroupedSection(
                        header: 'My Colour',
                        children: [_buildStaffColorPicker()],
                      ),
                    if (_appLockAvailable)
                      GroupedSection(
                        header: 'Security',
                        children: [
                          ListenableBuilder(
                            listenable: _biometrics,
                            builder: (context, _) => SwitchListTile.adaptive(
                              title: Text('Unlock with $_appLockLabel'),
                              subtitle: const Text(
                                'Require it to open the app, and after a minute in the background',
                              ),
                              secondary: Picon(PiconsDuotone.fingerprint),
                              value: _biometrics.isEnabled,
                              onChanged:
                                  _appLockBusy ? null : (val) => _setAppLock(val),
                            ),
                          ),
                        ],
                      ),
                    GroupedSection(
                      children: [
                        ListTile(
                          leading: Picon(PiconsDuotone.lock),
                          title: const Text('Change Password'),
                          trailing: Picon(
                            PiconsDuotone.caretRight,
                            size: 16,
                            color: Theme.of(context).colorScheme.onSurfaceVariant,
                          ),
                          onTap: () {
                            Navigator.push(
                              context,
                              MaterialPageRoute(builder: (_) => const ChangePasswordScreen()),
                            );
                          },
                        ),
                        ListTile(
                          title: const Text(
                            'Log Out',
                            textAlign: TextAlign.center,
                            style: TextStyle(color: AppColors.error),
                          ),
                          onTap: _logout,
                        ),
                      ],
                    ),
                    const SizedBox(height: 8),
                    Center(
                      child: TextButton(
                        onPressed: _showDeleteAccountDialog,
                        style: TextButton.styleFrom(
                          foregroundColor: Theme.of(context).colorScheme.onSurfaceVariant,
                        ),
                        child: const Text('Delete Account'),
                      ),
                    ),
                    const SizedBox(height: 16),
                  ],
                )),
    );
  }
}
