"""Mobile session tokens must not ride along in an Android backup.

The shipping manifest omits android:allowBackup. PackageParser on API 36
(the Flutter 3.41.7 targetSdk) then defaults the flag to true, and with no
backup scheme FullBackup copies the whole shared-preferences domain. That
domain is where the Flutter client writes the access token and the refresh
token. This test fails while that backup still includes the file and passes
once backup is turned off or the shared-preferences domain is excluded from
both cloud backup and device transfer.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

ANDROID_NS = "http://schemas.android.com/apk/res/android"
MANIFEST = (
    Path(__file__).resolve().parents[1]
    / "flutter_app/android/app/src/main/AndroidManifest.xml"
)
RES_XML = (
    Path(__file__).resolve().parents[1] / "flutter_app/android/app/src/main/res/xml"
)
# Legacy shared_preferences file. SharedPreferences.getInstance() writes here;
# the async DataStore API is not used by ApiClient.
TOKEN_PREFS_FILE = "FlutterSharedPreferences.xml"


def _android_attr(element: ET.Element, name: str) -> str | None:
    return element.get(f"{{{ANDROID_NS}}}{name}")


def _xml_resource(value: str | None) -> Path | None:
    """Resolve @xml/name to the app's res/xml file. Booleans are not files."""
    if not value or not value.startswith("@xml/"):
        return None
    path = RES_XML / f"{value.split('/', 1)[1]}.xml"
    return path if path.is_file() else None


def _rules_cover_token_file(root: ET.Element, section: str | None) -> bool:
    """Return True when the rules keep FlutterSharedPreferences out.

    Mirrors BackupAgent: an empty include map backs up the whole domain, and
    an include for any other domain does not. An exclude of the token file
    or of the shared-preferences domain removes it.
    """
    if section is None:
        includes = list(root.iter("include"))
        excludes = list(root.iter("exclude"))
    else:
        block = None
        for child in list(root):
            if child.tag == section:
                block = child
                break
        if block is None:
            return False
        includes = list(block.iter("include"))
        excludes = list(block.iter("exclude"))

    def _is_token_prefs(element: ET.Element) -> bool:
        domain = (element.get("domain") or "").lower()
        if domain not in {"sharedpref", "shared_prefs", "sp"}:
            return False
        path = (element.get("path") or "").strip()
        if path in {"", ".", "./"}:
            return True
        return Path(path).name == TOKEN_PREFS_FILE

    shared_includes = [item for item in includes if _is_token_prefs(item)]
    shared_excludes = [item for item in excludes if _is_token_prefs(item)]
    if shared_excludes and not shared_includes:
        return True
    if includes and not shared_includes:
        # Positive includes for other domains omit shared preferences.
        return True
    return False


def shared_preferences_backup_includes_token_file(manifest: Path = MANIFEST) -> bool:
    """Effective backup policy for the Flutter shared-preferences file.

    allowBackup omitted => true (PackageParser default). No scheme => the
    whole shared-preferences domain is copied. On targetSdk 31+, device
    transfer ignores legacy fullBackupContent, so that exclusion counts only
    when data-extraction rules also exclude the file for device-transfer.
    """
    root = ET.parse(manifest).getroot()
    application = root.find("application")
    assert application is not None
    allow_backup = _android_attr(application, "allowBackup")
    if allow_backup == "false":
        return False
    full_backup = _android_attr(application, "fullBackupContent")
    if full_backup == "false":
        cloud_excluded = True
    else:
        full_rules = _xml_resource(full_backup)
        cloud_excluded = bool(full_rules) and _rules_cover_token_file(
            ET.parse(full_rules).getroot(), None
        )
    extraction = _xml_resource(_android_attr(application, "dataExtractionRules"))
    if extraction is None:
        # No new scheme. Device transfer on targetSdk >= 31 ignores
        # fullBackupContent and copies everything. Cloud uses the legacy
        # rules when those exist, otherwise everything.
        device_excluded = False
        if full_backup is None:
            cloud_excluded = False
    else:
        rules = ET.parse(extraction).getroot()
        cloud_excluded = _rules_cover_token_file(rules, "cloud-backup")
        device_excluded = _rules_cover_token_file(rules, "device-transfer")
    return not (cloud_excluded and device_excluded)


def test_android_backup_does_not_include_session_preferences():
    included = shared_preferences_backup_includes_token_file()
    assert included is False, (
        "Android backup still includes FlutterSharedPreferences.xml, "
        "the file the mobile client uses for session tokens"
    )
