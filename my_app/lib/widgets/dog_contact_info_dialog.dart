import 'package:flutter/material.dart';
import 'package:picons/picons.dart';
import 'package:url_launcher/url_launcher.dart';
import '../models/dog.dart';

/// Staff's "Contact Info" on a dog: the dog's own contact and emergency
/// numbers first — the ones to ring by default — then who owns it, each with
/// their email and their own profile number when they have given one.
class DogContactInfoDialog extends StatelessWidget {
  final Dog dog;

  const DogContactInfoDialog({super.key, required this.dog});

  static Future<void> show(BuildContext context, Dog dog) => showDialog(
        context: context,
        builder: (_) => DogContactInfoDialog(dog: dog),
      );

  static String? _nonEmpty(String? value) =>
      value == null || value.trim().isEmpty ? null : value.trim();

  Future<void> _call(String phone) async {
    final uri = Uri.parse('tel:${Uri.encodeComponent(phone)}');
    if (await canLaunchUrl(uri)) await launchUrl(uri);
  }

  Future<void> _email(String email) async {
    final uri = Uri(scheme: 'mailto', path: email);
    if (await canLaunchUrl(uri)) await launchUrl(uri);
  }

  @override
  Widget build(BuildContext context) {
    final contact = _nonEmpty(dog.contactNumber);
    final emergency = _nonEmpty(dog.emergencyContactNumber);
    final owners = dog.allOwners;
    final labelStyle = Theme.of(context).textTheme.labelMedium;

    return AlertDialog(
      title: Text('${dog.name} — Contact Info'),
      contentPadding: const EdgeInsets.fromLTRB(8, 16, 8, 0),
      content: SingleChildScrollView(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            ListTile(
              leading: const Picon(PiconsDuotone.phone),
              title: const Text('Contact Number'),
              subtitle: Text(contact ?? 'Not provided'),
              onTap: contact == null ? null : () => _call(contact),
            ),
            ListTile(
              leading: const Picon(PiconsDuotone.firstAidKit),
              title: const Text('Emergency Contact'),
              subtitle: Text(emergency ?? 'Not provided'),
              onTap: emergency == null ? null : () => _call(emergency),
            ),
            if (owners.isNotEmpty) ...[
              const Divider(),
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 4, 16, 0),
                child: Text(owners.length == 1 ? 'Owner' : 'Owners', style: labelStyle),
              ),
              for (final owner in owners) ...[
                ListTile(
                  leading: const Picon(PiconsDuotone.user),
                  title: Text(owner.displayName),
                  // The username is the email for app sign-ups; show it once.
                  subtitle: owner.email.isEmpty || owner.email == owner.displayName
                      ? null
                      : Text(owner.email),
                  onTap: owner.email.isEmpty ? null : () => _email(owner.email),
                ),
                if (_nonEmpty(owner.phoneNumber) case final phone?)
                  ListTile(
                    contentPadding: const EdgeInsets.only(left: 56, right: 16),
                    dense: true,
                    leading: const Picon(PiconsDuotone.phone, size: 18),
                    title: Text(phone),
                    subtitle: const Text("Owner's own number"),
                    onTap: () => _call(phone),
                  ),
              ],
            ],
          ],
        ),
      ),
      actions: [
        TextButton(
          onPressed: () => Navigator.pop(context),
          child: const Text('Close'),
        ),
      ],
    );
  }
}
