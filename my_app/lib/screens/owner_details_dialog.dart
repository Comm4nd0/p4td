import 'package:flutter/material.dart';
import '../models/owner_profile.dart';

/// Who a client is: name and email. Phone numbers are kept on each dog
/// (contact and emergency numbers, under the dog's Contact Info), not on the
/// person, so there is one place to look and one to keep up to date.
class OwnerDetailsDialog extends StatelessWidget {
  final OwnerProfile ownerProfile;

  const OwnerDetailsDialog({super.key, required this.ownerProfile});

  @override
  Widget build(BuildContext context) {
    final labelStyle = Theme.of(context).textTheme.labelMedium;
    return AlertDialog(
      title: const Text('Owner Information'),
      content: SingleChildScrollView(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            // By name: the username is their email address, shown once below.
            Text('Name', style: labelStyle),
            Text(ownerProfile.displayName),
            const SizedBox(height: 16),
            Text('Email', style: labelStyle),
            Text(ownerProfile.email),
            const SizedBox(height: 12),
            Text(
              'Contact numbers and pickup instructions are on each dog\'s profile.',
              style: Theme.of(context).textTheme.bodySmall,
            ),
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
