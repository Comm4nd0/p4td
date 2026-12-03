"""The owner's consents the animal activity licence asks for on the client
form, one Yes/No answer per condition.

Stored on ``Dog.consents`` (and ``IntakeDog.consents`` until a booking form is
approved) as ``{key: True/False}``; a key that is missing has not been
answered. The keys are stored, so never rename one — add a new key instead.
The app keeps the same list, with the full wording, in
``my_app/lib/models/consents.dart``; change both together.

Conditions on the same form that are not a Yes/No consent live elsewhere:
7.1 (enrichment programme) is ``Dog.enrichment_plan``, 9.8 (which vet) is
``Dog.registered_vet`` and 17.1 (emergency contact) is
``Dog.emergency_contact_number``.
"""

#: (key, licence condition, short label for the activity log and review)
CONSENT_ITEMS = (
    ('fed_together', '6.1', 'Fed together'),
    ('vet_treatment', '9.7', 'Vet assessment, emergency treatment and medicines'),
    ('board_with_other_dogs', '13.1', 'Board with other dogs'),
    ('share_household_room', '13.2 & 16.1', 'Share a room with dogs from the same household'),
    ('crate', '13.6', 'Use of a crate'),
    ('walk_outside', '15.2', 'Walked outside the home/garden'),
    ('off_lead', '15.2', 'Let off the lead'),
    ('walk_with_other_dogs', '15.2', 'Walked with dogs from other households'),
)

CONSENT_KEYS = tuple(key for key, _, _ in CONSENT_ITEMS)
CONSENT_LABELS = {key: label for key, _, label in CONSENT_ITEMS}

_TRUE = {True, 'true', 'True', 'yes', 'Yes', 1, '1'}
_FALSE = {False, 'false', 'False', 'no', 'No', 0, '0'}


def clean_consents(value):
    """``value`` as a ``{key: bool}`` dict, or ValueError saying what is wrong.

    Accepts the dict itself or its JSON text (a multipart body — an edit that
    also changes the photo — sends it as a string). A null answer drops the
    key, i.e. "not answered".
    """
    if isinstance(value, str):
        import json
        if not value.strip():
            return {}
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError('consents must be a JSON object.')
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError('consents must be an object of condition keys to true/false.')
    unknown = sorted(set(value) - set(CONSENT_KEYS))
    if unknown:
        raise ValueError(f"Unknown consent: {', '.join(unknown)}.")
    cleaned = {}
    for key in CONSENT_KEYS:
        if key not in value or value[key] is None:
            continue
        answer = value[key]
        if answer in _TRUE and not isinstance(answer, float):
            cleaned[key] = True
        elif answer in _FALSE and not isinstance(answer, float):
            cleaned[key] = False
        else:
            raise ValueError(f'Consent {key} must be true or false.')
    return cleaned


def display_consent(consents, key):
    """'Yes', 'No' or '' (not answered), as the activity log shows it."""
    answer = (consents or {}).get(key)
    if answer is None:
        return ''
    return 'Yes' if answer else 'No'
