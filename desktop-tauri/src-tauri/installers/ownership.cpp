// Read-only ownership preflight. No profile enumeration, hive loading, elevation,
// process termination, registry writes, or application-data access.
#define UNICODE
#define _UNICODE
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <tlhelp32.h>
#include <msi.h>
#include <msiquery.h>
#include <wtypes.h>
#include <algorithm>
#include <filesystem>
#include <stdexcept>
#include <string>
#include <vector>

namespace tp {
using std::wstring;
namespace fs = std::filesystem;
constexpr auto message = L"TOKEN_PLACE_COMPETING_INSTALLER: token.place desktop ownership could not be verified. Uninstall the existing version first, or choose an empty, separate installation folder. Your existing app, settings and models have not been changed.";
constexpr auto temp_message = L"TOKEN_PLACE_TEMP_INSTALL_DIR: Choose an empty installation folder outside Windows temporary storage. If an existing installation is registered in a temporary folder, remove it explicitly first. Nothing was changed.";
constexpr auto uninstall_message = L"TOKEN_PLACE_UNINSTALL_REFUSED: The registered token.place installation and its folder could not be verified. Confirm the install location or contact support before retrying. Nothing was removed.";
constexpr auto running_message = L"TOKEN_PLACE_APP_RUNNING: Close token.place before installing or uninstalling, then retry. The app may be running or its process identity could not be verified. No process was stopped.";
constexpr auto predecessor_message = L"TOKEN_PLACE_UNSAFE_MSI_PREDECESSOR: Automatic upgrade of this token.place MSI is not supported because its shutdown protection could not be verified. Close token.place and uninstall the existing version first, then run this installer again. This attempt has not changed your existing app, settings or models and has not stopped any process.";
// Pinned Tauri 2.10.1: UUIDv5(DNS, product_name + ".exe.app.x64").
// The metadata regression checks this against tauri.conf.json.
constexpr auto upgrade_code = L"{61BCCD0F-B931-572E-902A-C30BB99AC600}";
struct Failure : std::runtime_error { Failure() : runtime_error("ownership not verified") {} };
void require(bool ok) { if (!ok) throw Failure(); }
bool equal(const wstring& a, const wstring& b) {
    return CompareStringOrdinal(a.c_str(), -1, b.c_str(), -1, TRUE) == CSTR_EQUAL;
}
wstring unquote(wstring value) {
    if (value.size() >= 2 && value.front() == L'"' && value.back() == L'"')
        value = value.substr(1, value.size() - 2);
    require(value.find(L'"') == wstring::npos);
    return value;
}
// Resolve the nearest existing ancestor through a handle, including junctions,
// symlinks, short names and mapped drive aliases. Never create the destination.
wstring canonical(const wstring& input) {
    fs::path path(unquote(input));
    require(path.is_absolute() && path.has_root_name());
    path = path.lexically_normal();
    // MSI costing appends a separator even when the target does not exist yet.
    // Remove that empty final component, retaining drive/volume roots.
    if (!path.has_filename() && path != path.root_path()) path = path.parent_path();
    std::vector<fs::path> missing;
    for (;;) {
        HANDLE handle = CreateFileW(path.c_str(), 0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
            OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, nullptr);
        if (handle != INVALID_HANDLE_VALUE) {
            wchar_t buffer[32768];
            DWORD n = GetFinalPathNameByHandleW(handle, buffer, 32768, VOLUME_NAME_GUID);
            if (!n) {
                // Network volumes do not have a Windows volume GUID. Accept
                // the normalized DOS result only when it names a UNC path.
                const auto dos = GetFinalPathNameByHandleW(handle, buffer, 32768, VOLUME_NAME_DOS);
                if (dos >= 8 && dos < 32768 && equal(wstring(buffer, 8), L"\\\\?\\UNC\\"))
                    n = dos;
            }
            CloseHandle(handle);
            require(n && n < 32768);
            fs::path resolved(wstring(buffer, n));
            for (auto it = missing.rbegin(); it != missing.rend(); ++it) resolved /= *it;
            auto result = resolved.wstring();
            while (result.size() > 1 && result.back() == L'\\') result.pop_back();
            return result;
        }
        DWORD error = GetLastError();
        require(error == ERROR_FILE_NOT_FOUND || error == ERROR_PATH_NOT_FOUND);
        require(path.has_filename() && path.parent_path() != path);
        missing.push_back(path.filename());
        path = path.parent_path();
    }
}
bool contains(const wstring& parent, const wstring& child) {
    return equal(parent, child) || (child.size() > parent.size() &&
        child[parent.size()] == L'\\' && equal(parent, child.substr(0, parent.size())));
}
wstring environment(const wchar_t* name) {
    wchar_t buffer[32768];
    DWORD n = GetEnvironmentVariableW(name, buffer, 32768);
    require(n < 32768);
    return n ? wstring(buffer, n) : wstring{};
}
wstring lexical_install_path(const wstring& path) {
    auto spelling = fs::path(unquote(path)).lexically_normal().make_preferred().wstring();
    constexpr auto extended = L"\\\\?\\";
    constexpr auto extended_unc = L"\\\\?\\UNC\\";
    if (spelling.size() > 8 && equal(spelling.substr(0, 8), extended_unc))
        spelling = L"\\\\" + spelling.substr(8);
    else if (spelling.size() > 4 && equal(spelling.substr(0, 4), extended))
        spelling = spelling.substr(4);
    while (spelling.size() > 1 && spelling.back() == L'\\') spelling.pop_back();
    return spelling;
}
bool in_temporary_storage(const wstring& target, const std::vector<wstring>& roots) {
    // Check the spelled path and the resolved path (including missing leaf
    // directories beneath junctions), with case-insensitive segment boundaries.
    const auto resolved = canonical(target);
    const auto lexical = lexical_install_path(target);
    for (const auto& root : roots) {
        if (root.empty()) continue;
        if (contains(lexical_install_path(root), lexical) || contains(canonical(root), resolved)) return true;
    }
    return false;
}
std::vector<wstring> temporary_install_roots() {
    wchar_t buffer[32768];
    DWORD n = GetTempPathW(32768, buffer);
    require(n && n < 32768);
    std::vector<wstring> roots{wstring(buffer, n), environment(L"TEMP"), environment(L"TMP")};
    for (auto key : {L"LOCALAPPDATA", L"SystemRoot"}) {
        auto base = environment(key);
        if (!base.empty()) roots.push_back((fs::path(base) / L"Temp").wstring());
    }
    return roots;
}
bool overlaps(const wstring& a, const wstring& b) { return contains(a, b) || contains(b, a); }
struct PackageIdentity { wstring product; wstring package; };
bool same_package(const PackageIdentity& a, const PackageIdentity& b) {
    return !a.product.empty() && !a.package.empty() && equal(a.product, b.product) && equal(a.package, b.package);
}
void verify_predecessor(const PackageIdentity& installed, const PackageIdentity& current,
                        const std::vector<PackageIdentity>& audited, bool installed_machine,
                        bool unmodified_registration) {
    require(installed_machine && unmodified_registration);
    require(same_package(installed, current) || std::any_of(audited.begin(), audited.end(),
        [&](const PackageIdentity& candidate) { return same_package(installed, candidate); }));
}
// A matching basename is only a discovery hint, never authority to stop a process.
// Unknown identity is a refusal, including a process exiting during inspection.
void verify_process_identity(const wstring& target, const wstring& image, bool known, bool same_file) {
    require(known && !image.empty() && !contains(target, image) && !same_file);
}
wstring process_image(const wstring& image) {
    // canonical() supports future installation paths; process images must exist.
    std::error_code error;
    require(fs::is_regular_file(image, error) && !error);
    return canonical(image);
}
#ifndef TOKEN_PLACE_POLICY_TEST
void verify_not_running(const wstring& root, const wstring& binary) {
    auto target = canonical(root);
    HANDLE snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    require(snapshot != INVALID_HANDLE_VALUE);
    try {
        PROCESSENTRY32W entry{}; entry.dwSize = sizeof(entry);
        BOOL found = Process32FirstW(snapshot, &entry);
        while (found) {
            if (equal(entry.szExeFile, binary)) {
                HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, entry.th32ProcessID);
                require(process != nullptr);
                wchar_t image[32768]; DWORD size = 32768;
                bool queried = QueryFullProcessImageNameW(process, 0, image, &size) != 0;
                CloseHandle(process);
                require(queried);
                std::error_code error;
                auto resolved = process_image(image);
                auto executable = fs::path(root) / binary;
                bool exists = fs::exists(executable, error);
                require(!error);
                bool same = exists && fs::equivalent(executable, image, error);
                require(!error);
                verify_process_identity(target, resolved, true, same);
            }
            found = Process32NextW(snapshot, &entry);
        }
        require(GetLastError() == ERROR_NO_MORE_FILES);
    } catch (...) { CloseHandle(snapshot); throw; }
    CloseHandle(snapshot);
}
#endif
void verify_requested_upgrade_target(const wstring& requested, const wstring& installed) {
    // MSI maintenance costing can silently replace an explicit INSTALLDIR with
    // component history. Reject a changed request before that evidence is lost.
    if (!requested.empty() && !installed.empty())
        require(canonical(requested) == canonical(installed));
}
bool empty_target(const wstring& path) {
    std::error_code error;
    bool exists = fs::exists(path, error);
    require(!error);
    if (!exists) return true;
    bool empty = fs::is_directory(path, error) && fs::is_empty(path, error);
    require(!error);
    return empty;
}
void verify_owned_tree(const wstring& root) {
    // An owned top-level directory does not authorize writes through an embedded
    // junction/symlink into a different installation (or arbitrary user data).
    for (const auto& entry : fs::recursive_directory_iterator(root)) {
        DWORD attributes = GetFileAttributesW(entry.path().c_str());
        require(attributes != INVALID_FILE_ATTRIBUTES && !(attributes & FILE_ATTRIBUTE_REPARSE_POINT));
    }
}
void write_result(const wchar_t* path, const wstring& target) {
    // Write the whole Unicode INI explicitly. WritePrivateProfileStringW creates
    // ANSI files unless a UTF-16 BOM already exists, corrupting non-ACP paths.
    require(target.find_first_of(L"\r\n") == wstring::npos);
    wstring contents = L"\xfeff[ownership]\r\ntarget=" + target + L"\r\n";
    HANDLE file = CreateFileW(path, GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, FILE_ATTRIBUTE_TEMPORARY, nullptr);
    require(file != INVALID_HANDLE_VALUE);
    DWORD length = static_cast<DWORD>(contents.size() * sizeof(wchar_t)), written = 0;
    bool ok = WriteFile(file, contents.data(), length, &written, nullptr) != 0;
    CloseHandle(file);
    require(ok && written == length);
}
struct Owner { bool msi; bool current_user; wstring root; wstring identity; wstring file_id = L""; };
// Pure policy: "upgrade" is established by a verified owner, never /UPDATE or
// Installed. A retained owner is used only within NSIS after its own uninstaller.
bool authorize(bool msi, const wstring& target, const std::vector<Owner>& owners,
               bool empty, const wstring& retained = L"") {
    const Owner* own = nullptr;
    bool competing = false;
    for (size_t i = 0; i < owners.size(); ++i)
        for (size_t j = i + 1; j < owners.size(); ++j)
            require(owners[i].file_id.empty() || owners[i].file_id != owners[j].file_id);
    for (const auto& owner : owners) {
        if (owner.msi == msi && (msi || owner.current_user)) {
            require(!own);
            own = &owner;
        } else {
            competing = true;
            require(!overlaps(target, owner.root));
        }
    }
    if (own) { require(target == own->root); return true; }
    if (!retained.empty()) { require(target == retained); return true; }
    require(!competing && empty);
    return false;
}

// Removal never inherits fresh-install or retained-upgrade authority.
void authorize_uninstall(bool msi, const wstring& target, const std::vector<Owner>& owners,
                         const wstring& identity) {
    require(!target.empty() && !identity.empty());
    require(authorize(msi, target, owners, false));
    require(std::any_of(owners.begin(), owners.end(), [&](const Owner& owner) {
        return owner.msi == msi && (msi ? !owner.current_user : owner.current_user) &&
            equal(owner.root, target) && equal(owner.identity, identity);
    }));
}

void verify_uninstall_directory(const wstring& target) {
    // Require the actual removal path to be a directory without reparse-point
    // components, before inspecting its contents. A volume root is not an app.
    auto path = fs::path(target);
    for (const auto& part : path.relative_path())
        require(part != L"." && part != L"..");
    if (!path.has_filename() && path != path.root_path()) path = path.parent_path();
    require(path.is_absolute() && path.has_root_name() && path != path.root_path());
    for (auto current = path; current != current.root_path(); current = current.parent_path()) {
        DWORD attributes = GetFileAttributesW(current.c_str());
        require(attributes != INVALID_FILE_ATTRIBUTES && (attributes & FILE_ATTRIBUTE_DIRECTORY) &&
            !(attributes & FILE_ATTRIBUTE_REPARSE_POINT));
    }
    verify_owned_tree(path.wstring());
}

#ifndef TOKEN_PLACE_POLICY_TEST
struct Key {
    HKEY value = nullptr;
    ~Key() { if (value) RegCloseKey(value); }
};
bool open(HKEY hive, const wstring& name, REGSAM view, Key& key) {
    auto result = RegOpenKeyExW(hive, name.c_str(), 0, KEY_READ | view, &key.value);
    if (result == ERROR_FILE_NOT_FOUND) return false;
    require(result == ERROR_SUCCESS);
    return true;
}
wstring string(HKEY key, const wchar_t* name, bool candidate = false) {
    DWORD type = 0, size = 0;
    auto result = RegQueryValueExW(key, name, nullptr, &type, nullptr, &size);
    if (result == ERROR_FILE_NOT_FOUND) return L"";
    require(result == ERROR_SUCCESS && (type == REG_SZ || (candidate && type == REG_EXPAND_SZ)) && size >= sizeof(wchar_t) && size < 65536);
    std::vector<wchar_t> buffer(size / sizeof(wchar_t) + 1, 0);
    require(RegQueryValueExW(key, name, nullptr, &type, reinterpret_cast<BYTE*>(buffer.data()), &size) == ERROR_SUCCESS);
    require((type == REG_SZ || (candidate && type == REG_EXPAND_SZ)) && size >= sizeof(wchar_t) && size % sizeof(wchar_t) == 0);
    require(buffer[size / sizeof(wchar_t) - 1] == 0 && wcslen(buffer.data()) + 1 == size / sizeof(wchar_t));
    return buffer.data();
}
wstring product_info(const wstring& product, const wchar_t* property) {
    wchar_t buffer[32768]; DWORD size = 32768;
    require(MsiGetProductInfoW(product.c_str(), property, buffer, &size) == ERROR_SUCCESS);
    require(size != 0);
    return buffer;
}
std::vector<wstring> related_products() {
    std::vector<wstring> products;
    for (DWORD index = 0;; ++index) {
        wchar_t product[39];
        auto result = MsiEnumRelatedProductsW(upgrade_code, 0, index, product);
        if (result == ERROR_NO_MORE_ITEMS) return products;
        require(result == ERROR_SUCCESS);
        products.emplace_back(product);
    }
}
std::vector<Owner> inventory(const wstring& name, const wstring& publisher,
                             const wstring& binary) {
    std::vector<Owner> owners;
    auto related = related_products();
    SYSTEM_INFO system{};
    GetNativeSystemInfo(&system);
    std::vector<REGSAM> views{KEY_WOW64_32KEY};
    if (system.wProcessorArchitecture != PROCESSOR_ARCHITECTURE_INTEL) views.push_back(KEY_WOW64_64KEY);
    for (auto hive : {HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE}) {
        for (REGSAM view : views) {
            // HKCU\Software (except Classes) is shared between registry views.
            // Do not count the very same authority twice. HKLM's two uninstall
            // views are distinct and must retain duplicate-authority detection.
            if (hive == HKEY_CURRENT_USER && view == KEY_WOW64_64KEY) continue;
            Key uninstall;
            if (!open(hive, L"Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall", view, uninstall)) continue;
            for (DWORD index = 0;; ++index) {
                wchar_t child[256]; DWORD length = 256;
                auto result = RegEnumKeyExW(uninstall.value, index, child, &length, nullptr, nullptr, nullptr, nullptr);
                if (result == ERROR_NO_MORE_ITEMS) break;
                require(result == ERROR_SUCCESS);
                Key key; require(open(uninstall.value, child, view, key));
                bool related_msi = std::any_of(related.begin(), related.end(), [&](const wstring& code) { return equal(code, child); });
                wstring display;
                try { display = string(key.value, L"DisplayName", true); }
                catch (const Failure&) {
                    // Malformed metadata of an unrelated application does not
                    // establish token.place authority. Its exact NSIS key does.
                    require(!equal(child, name) && !related_msi);
                    continue;
                }
                // A stale named NSIS key is still authority evidence, not absence.
                if (!equal(display, name) && !equal(child, name) && !related_msi) continue;
                require(equal(display, name) && equal(string(key.value, L"Publisher"), publisher));
                DWORD type = 0, flag = 0, size = sizeof(flag);
                result = RegQueryValueExW(key.value, L"WindowsInstaller", nullptr, &type, reinterpret_cast<BYTE*>(&flag), &size);
                bool msi = result == ERROR_SUCCESS && type == REG_DWORD && size == sizeof(flag) && flag == 1;
                require(msi || result == ERROR_FILE_NOT_FOUND);
                auto root = unquote(string(key.value, L"InstallLocation"));
                require(!root.empty() && fs::is_regular_file(fs::path(root) / binary));
                require(contains(canonical(root), canonical((fs::path(root) / binary).wstring())));
                if (msi) {
                    require(equal(product_info(child, INSTALLPROPERTY_INSTALLEDPRODUCTNAME), name));
                    require(equal(product_info(child, INSTALLPROPERTY_PUBLISHER), publisher));
                    require(equal(canonical(product_info(child, INSTALLPROPERTY_INSTALLLOCATION)), canonical(root)));
                } else {
                    require(equal(child, name));
                    auto command = string(key.value, L"UninstallString");
                    auto executable = (fs::path(root) / L"uninstall.exe").wstring();
                    require(equal(command, L"\"" + executable + L"\"") && fs::is_regular_file(executable));
                    Key remembered;
                    require(open(hive, L"Software\\" + publisher + L"\\" + name, view, remembered));
                    require(equal(canonical(string(remembered.value, L"")), canonical(root)));
                }
                Owner owner{msi, hive == HKEY_CURRENT_USER, canonical(root), child};
                HANDLE file = CreateFileW((fs::path(root) / binary).c_str(), 0,
                    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr, OPEN_EXISTING, 0, nullptr);
                require(file != INVALID_HANDLE_VALUE);
                BY_HANDLE_FILE_INFORMATION info{};
                bool queried = GetFileInformationByHandle(file, &info) != 0;
                CloseHandle(file);
                require(queried);
                owner.file_id = std::to_wstring(info.dwVolumeSerialNumber) + L":" +
                    std::to_wstring(info.nFileIndexHigh) + L":" + std::to_wstring(info.nFileIndexLow);
                owners.push_back(owner);
            }
        }
    }
    // A related installed product with missing/malformed ARP evidence is not an
    // absent competitor. Never let a damaged display name bypass NSIS refusal.
    for (const auto& product : related)
        require(std::any_of(owners.begin(), owners.end(), [&](const Owner& owner) { return owner.msi && equal(owner.identity, product); }));
    return owners;
}
void verify_uninstall_target(bool msi, const wstring& target, const wstring& name,
                             const wstring& publisher, const wstring& binary,
                             const wstring& identity) {
    authorize_uninstall(msi, canonical(target), inventory(name, publisher, binary), identity);
    verify_uninstall_directory(target);
}

#endif
} // namespace tp

#if defined(TOKEN_PLACE_MSI)
namespace {
struct MsiHandle {
    MSIHANDLE value = 0;
    ~MsiHandle() { if (value) MsiCloseHandle(value); }
};
void predecessor_check(MSIHANDLE session, const wchar_t* phase, UINT actual,
                       UINT expected = ERROR_SUCCESS) {
    if (actual == expected) return;
    MsiHandle record{MsiCreateRecord(3)};
    if (record.value) {
        MsiRecordSetStringW(record.value, 0,
            L"TOKEN_PLACE_MSI_PREDECESSOR_CHECK: [1] status=[2] expected=[3]");
        MsiRecordSetStringW(record.value, 1, phase);
        MsiRecordSetInteger(record.value, 2, static_cast<int>(actual));
        MsiRecordSetInteger(record.value, 3, static_cast<int>(expected));
        MsiProcessMessage(session, INSTALLMESSAGE_INFO, record.value);
    }
    tp::require(false);
}
std::wstring database_property(MSIHANDLE session, MSIHANDLE database, const wchar_t* name) {
    MsiHandle view, record, parameter{MsiCreateRecord(1)};
    predecessor_check(session, L"query-record", parameter.value ? ERROR_SUCCESS : ERROR_INVALID_HANDLE);
    predecessor_check(session, L"query-parameter", MsiRecordSetStringW(parameter.value, 1, name));
    predecessor_check(session, L"query-view", MsiDatabaseOpenViewW(database,
        L"SELECT `Value` FROM `Property` WHERE `Property` = ?", &view.value));
    predecessor_check(session, L"query-execute", MsiViewExecute(view.value, parameter.value));
    predecessor_check(session, L"query-fetch", MsiViewFetch(view.value, &record.value));
    wchar_t buffer[32768]; DWORD size = 32768;
    predecessor_check(session, L"query-string", MsiRecordGetStringW(record.value, 1, buffer, &size));
    predecessor_check(session, L"query-nonempty", size ? ERROR_SUCCESS : ERROR_INVALID_DATA);
    return buffer;
}
std::wstring registered_property(MSIHANDLE session, const std::wstring& product, const wchar_t* name) {
    wchar_t buffer[32768]; DWORD size = 32768;
    predecessor_check(session, name, MsiGetProductInfoExW(product.c_str(), nullptr, MSIINSTALLCONTEXT_MACHINE,
        name, buffer, &size));
    return buffer;
}
void verify_predecessor_protection(MSIHANDLE session, const std::wstring& product) {
    // Never open the cached MSI: MsiOpenDatabase is prohibited in custom actions.
    // Match registered identities to audited packages, not a version or marker.
    MsiHandle database{MsiGetActiveDatabase(session)}, summary;
    predecessor_check(session, L"active-database", database.value ? ERROR_SUCCESS : ERROR_INVALID_HANDLE);
    predecessor_check(session, L"authored-shutdown-policy",
        database_property(session, database.value, L"MSIRESTARTMANAGERCONTROL") == L"DisableShutdown" ? ERROR_SUCCESS : ERROR_INVALID_DATA);
    predecessor_check(session, L"summary-open", MsiGetSummaryInformationW(database.value, nullptr, 0, &summary.value));
    wchar_t package[39]; DWORD size = 39; UINT type = 0;
    int integer_value = 0; FILETIME time_value{};
    predecessor_check(session, L"summary-package-code", MsiSummaryInfoGetPropertyW(summary.value, 9 /* PID_REVNUMBER */, &type,
        &integer_value, &time_value, package, &size));
    predecessor_check(session, L"summary-package-shape", type == VT_LPSTR && size == 38 ? ERROR_SUCCESS : ERROR_INVALID_DATA);
    tp::PackageIdentity current{database_property(session, database.value, L"ProductCode"), package};
    tp::PackageIdentity installed{product, registered_property(session, product, INSTALLPROPERTY_PACKAGECODE)};
    bool machine = registered_property(session, product, INSTALLPROPERTY_PRODUCTSTATE) == L"5";
    bool clean = registered_property(session, product, INSTALLPROPERTY_TRANSFORMS).empty();
    wchar_t patch[39], target[39]; MSIINSTALLCONTEXT context{}; DWORD sid_size = 0;
    predecessor_check(session, L"registered-machine-state", machine ? ERROR_SUCCESS : ERROR_INVALID_DATA);
    predecessor_check(session, L"registered-transforms-empty", clean ? ERROR_SUCCESS : ERROR_INVALID_DATA);
    predecessor_check(session, L"registered-patches-empty", MsiEnumPatchesExW(product.c_str(), nullptr, MSIINSTALLCONTEXT_MACHINE,
        MSIPATCHSTATE_ALL, 0, patch, target, &context, nullptr, &sid_size), ERROR_NO_MORE_ITEMS);
    // No published predecessor has audited refusal-only shutdown protection.
    // Future entries require artifact identity/configuration evidence and tests;
    // never trust a version range, a public property, or a generic fixture ID.
    const std::vector<tp::PackageIdentity> audited_predecessors{};
    try { tp::verify_predecessor(installed, current, audited_predecessors, machine, clean); }
    catch (...) { predecessor_check(session, L"audited-package-identity", ERROR_INVALID_DATA); }
}
std::wstring packaged_binary(MSIHANDLE session) {
    // Bind to the main component's File table row, never a public property that
    // msiexec callers can override (especially on the uninstall-only path).
    MsiHandle database{MsiGetActiveDatabase(session)}, view, record;
    tp::require(database.value != 0);
    tp::require(MsiDatabaseOpenViewW(database.value,
        L"SELECT `FileName` FROM `File` WHERE `File` = 'Path'", &view.value) == ERROR_SUCCESS);
    tp::require(MsiViewExecute(view.value, 0) == ERROR_SUCCESS);
    tp::require(MsiViewFetch(view.value, &record.value) == ERROR_SUCCESS);
    wchar_t buffer[32768]; DWORD size = 32768;
    tp::require(MsiRecordGetStringW(record.value, 1, buffer, &size) == ERROR_SUCCESS);
    std::wstring name(buffer);
    auto separator = name.find(L'|');
    if (separator != std::wstring::npos) name = name.substr(separator + 1);
    tp::require(!name.empty() && name.find_first_of(L"\\/:") == std::wstring::npos);
    return name;
}
std::wstring property(MSIHANDLE session, const wchar_t* name) {
    wchar_t buffer[32768]; DWORD size = 32768;
    tp::require(MsiGetPropertyW(session, name, buffer, &size) == ERROR_SUCCESS);
    return buffer;
}
std::wstring target_path(MSIHANDLE session) {
    wchar_t buffer[32768]; DWORD size = 32768;
    tp::require(MsiGetTargetPathW(session, L"INSTALLDIR", buffer, &size) == ERROR_SUCCESS);
    return buffer;
}
UINT refusal(MSIHANDLE session, const wchar_t* message = tp::message) {
    MSIHANDLE record = MsiCreateRecord(1);
    MsiRecordSetStringW(record, 0, message);
    MsiProcessMessage(session, INSTALLMESSAGE_ERROR, record);
    MsiCloseHandle(record);
    return ERROR_INSTALL_FAILURE;
}
tp::Owner related(MSIHANDLE session) {
    wchar_t product[39]; tp::Owner own{true, false, L"", L""};
    auto upgrade = property(session, L"UpgradeCode");
    tp::require(tp::equal(upgrade, tp::upgrade_code));
    for (DWORD index = 0;; ++index) {
        auto result = MsiEnumRelatedProductsW(upgrade.c_str(), 0, index, product);
        if (result == ERROR_NO_MORE_ITEMS) break;
        tp::require(result == ERROR_SUCCESS && own.identity.empty());
        tp::require(tp::equal(tp::product_info(product, INSTALLPROPERTY_INSTALLEDPRODUCTNAME), property(session, L"ProductName")));
        own.root = tp::product_info(product, INSTALLPROPERTY_INSTALLLOCATION);
        own.identity = product;
    }
    return own;
}
}
extern "C" __declspec(dllexport) UINT __stdcall TokenPlaceResolve(MSIHANDLE session) {
    try {
        auto own = related(session);
        auto requested = property(session, L"INSTALLDIR");
        tp::verify_requested_upgrade_target(requested, own.root);
        if (!own.root.empty() && requested.empty())
            tp::require(MsiSetPropertyW(session, L"INSTALLDIR", own.root.c_str()) == ERROR_SUCCESS);
        return ERROR_SUCCESS;
    } catch (...) { return refusal(session); }
}
extern "C" __declspec(dllexport) UINT __stdcall TokenPlaceVerify(MSIHANDLE session) {
    try {
        // After InstallValidate, REMOVE reflects full feature removal even if
        // selected in the UI. Use authored identity, not public MSI properties.
        if (tp::equal(property(session, L"REMOVE"), L"ALL")) {
            try {
                MsiHandle database{MsiGetActiveDatabase(session)};
                tp::require(database.value != 0);
                tp::verify_uninstall_target(true, target_path(session),
                    database_property(session, database.value, L"ProductName"),
                    database_property(session, database.value, L"Manufacturer"),
                    packaged_binary(session),
                    database_property(session, database.value, L"ProductCode"));
                return ERROR_SUCCESS;
            } catch (...) { return refusal(session, tp::uninstall_message); }
        }
        auto target = target_path(session);
        if (tp::in_temporary_storage(target, tp::temporary_install_roots()))
            return refusal(session, tp::temp_message);
        auto owners = tp::inventory(property(session, L"ProductName"), property(session, L"Manufacturer"), packaged_binary(session));
        auto own = related(session);
        for (const auto& owner : owners) if (owner.msi)
            tp::require(!own.root.empty() && tp::equal(owner.root, tp::canonical(own.root)) && tp::equal(owner.identity, own.identity));
        bool upgrade = tp::authorize(true, tp::canonical(target), owners, tp::empty_target(target));
        tp::require(upgrade == !own.root.empty());
        if (upgrade) tp::verify_owned_tree(target);
        if (upgrade) {
            try { verify_predecessor_protection(session, own.identity); }
            catch (...) { return refusal(session, tp::predecessor_message); }
        }
        return ERROR_SUCCESS;
    } catch (...) { return refusal(session); }
}
extern "C" __declspec(dllexport) UINT __stdcall TokenPlaceProcesses(MSIHANDLE session) {
    try {
        tp::require(property(session, L"MSIRESTARTMANAGERCONTROL") == L"DisableShutdown");
        auto target = target_path(session);
        // Maintenance/uninstall must inspect the registered target even if a
        // caller supplies another INSTALLDIR. Fresh installs use the costed one.
        auto own = related(session);
        if (!own.root.empty()) target = own.root;
        tp::verify_not_running(target, packaged_binary(session));
        return ERROR_SUCCESS;
    } catch (...) { return refusal(session, tp::running_message); }
}
#elif !defined(TOKEN_PLACE_POLICY_TEST)
int wmain(int argc, wchar_t** argv) {
    try {
        if (argc == 4 && tp::equal(argv[1], L"--processes")) {
            tp::verify_not_running(argv[2], argv[3]);
            return 0;
        }
        if (argc == 6 && tp::equal(argv[1], L"--uninstall")) {
            tp::verify_uninstall_target(false, argv[2], argv[3], argv[4], argv[5], argv[3]);
            return 0;
        }
        tp::require(argc == 8);
        auto target = tp::canonical(argv[1]);
        bool preview = tp::equal(argv[7], L"preview");
        // Report any unsafe location before ownership/emptiness can mask it.
        if (tp::in_temporary_storage(argv[1], tp::temporary_install_roots())) {
            if (preview) {
                try {
                    if (tp::inventory(argv[2], argv[3], argv[4]).empty()) return 21;
                } catch (...) { /* Unverified ownership must not select a new default. */ }
            }
            return 20;
        }
        auto owners = tp::inventory(argv[2], argv[3], argv[4]);
        // Preview permits a fresh GUI user to choose a different empty folder.
        // Ownership conflicts still fail here; strict validation runs before
        // old-owner removal and before any installation writes.
        bool upgrade = tp::authorize(false, target, owners,
            preview || tp::empty_target(argv[1]), argv[5]);
        if (upgrade && tp::fs::exists(argv[1])) tp::verify_owned_tree(argv[1]);
        // Only the installer's private temporary directory receives this result.
        tp::write_result(argv[6], target);
        return upgrade ? 10 : 0;
    } catch (...) { return 1638; }
}
#endif
