// This executable excludes registry/MSI discovery and uses only synthetic owners
// and a caller-supplied disposable directory. Safe to run without installation.
#define TOKEN_PLACE_POLICY_TEST
#include "ownership.cpp"
#include <iostream>
#include <cstdlib>

int wmain(int argc, wchar_t** argv) {
    try {
        if (argc == 3 && tp::equal(argv[1], L"--assert-network-canonical")) {
            const std::wstring path(argv[2]);
            tp::require(path.rfind(L"\\\\127.0.0.1\\", 0) == 0);
            HANDLE handle = CreateFileW(path.c_str(), 0,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
                OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, nullptr);
            tp::require(handle != INVALID_HANDLE_VALUE);
            wchar_t buffer[32768];
            const auto guid = GetFinalPathNameByHandleW(handle, buffer, 32768, VOLUME_NAME_GUID);
            CloseHandle(handle);
            tp::require(guid == 0);
            tp::require(tp::canonical(path).rfind(L"\\\\?\\UNC\\", 0) == 0);
            return 0;
        }
        tp::require(argc == 2);
        const tp::wstring a = L"\\\\?\\Volume{test}\\a", b = L"\\\\?\\Volume{test}\\b";
        int cases = 0;
        const tp::PackageIdentity current{L"current-product", L"current-package"};
        const tp::PackageIdentity audited{L"protected-product", L"protected-package"};
        for (const auto& installed : {current, audited,
                tp::PackageIdentity{L"legacy-product", L"legacy-package"},
                tp::PackageIdentity{current.product, L"changed-package"},
                tp::PackageIdentity{L"changed-product", current.package},
                tp::PackageIdentity{L"", L""}}) {
            for (bool machine : {false, true}) for (bool clean : {false, true}) {
                bool allowed = true;
                try { tp::verify_predecessor(installed, current, {audited}, machine, clean); }
                catch (const tp::Failure&) { allowed = false; }
                tp::require(allowed == (machine && clean &&
                    (tp::same_package(installed, current) || tp::same_package(installed, audited))));
                ++cases;
            }
        }
        bool unaudited_rejected = false;
        try { tp::verify_predecessor(audited, current, {}, true, true); }
        catch (const tp::Failure&) { unaudited_rejected = true; }
        tp::require(unaudited_rejected);
        ++cases;
        for (auto image : {a + L"\\app.exe", a + L"\\child\\app.exe", b + L"\\app.exe", tp::wstring()}) {
            for (bool known : {false, true}) for (bool same_file : {false, true}) {
                bool allowed = true;
                try { tp::verify_process_identity(a, image, known, same_file); }
                catch (const tp::Failure&) { allowed = false; }
                tp::require(allowed == (known && !same_file && image == b + L"\\app.exe"));
                ++cases;
            }
        }
        auto check = [&](bool allowed, bool msi, const tp::wstring& target,
                         std::vector<tp::Owner> owners, bool empty,
                         const tp::wstring& retained = L"") {
            bool actual = true;
            try { tp::authorize(msi, target, owners, empty, retained); }
            catch (const tp::Failure&) { actual = false; }
            if (actual != allowed) throw std::runtime_error("policy case " + std::to_string(cases));
            ++cases;
        };
        for (bool msi : {false, true}) {
            tp::Owner own{msi, true, a, L"own"}, other{!msi, false, b, L"other"};
            check(true, msi, a, {}, true);
            check(false, msi, a, {}, false);
            check(true, msi, a, {own}, false);
            check(false, msi, b, {own}, true);
            check(true, msi, a, {own, other}, false);
            check(false, msi, a, {other}, true);
            check(false, msi, a, {own, own}, false);
            own.file_id = other.file_id = L"same-hard-linked-executable";
            check(false, msi, a, {own, other}, false);
            own.file_id.clear();
            other.file_id.clear();
            for (auto conflict : {a, a + L"\\child", tp::wstring(L"\\\\?\\Volume{test}")}) {
                other.root = conflict;
                check(false, msi, a, {own, other}, false);
                check(false, msi, a, {other}, true, a);
            }
            other.root = b;
            check(true, msi, a, {other}, false, a);
            check(false, msi, b, {other}, false, a);
            other.root = a + L"-separate";
            check(true, msi, a, {own, other}, false);
        }
        auto check_removal = [&](bool expected, bool msi, const tp::wstring& target,
                                 std::vector<tp::Owner> owners, const tp::wstring& identity) {
            bool allowed = true;
            try { tp::authorize_uninstall(msi, target, owners, identity); }
            catch (const tp::Failure&) { allowed = false; }
            tp::require(allowed == expected);
            ++cases;
        };
        for (bool msi : {false, true}) {
            const tp::Owner owner{msi, !msi, a, L"registered"};
            const tp::Owner disjoint{!msi, msi, b, L"other"};
            check_removal(true, msi, a, {owner}, owner.identity);
            check_removal(true, msi, a, {owner, disjoint}, owner.identity);
            check_removal(false, msi, a, {}, owner.identity);
            check_removal(false, msi, b, {owner}, owner.identity);
            check_removal(false, msi, a, {owner}, L"different");
            check_removal(false, msi, a, {owner}, L"");
            check_removal(false, msi, a, {owner, owner}, owner.identity);
            check_removal(false, msi, a, {{msi, msi, a, owner.identity}}, owner.identity);
            check_removal(false, msi, a, {{!msi, msi, a, owner.identity}}, owner.identity);
        }
        auto root = tp::fs::absolute(argv[1]);
        tp::require(!tp::fs::exists(root));
        tp::fs::create_directories(root / L"exists");
        auto temp = (root / L"exists").wstring();
        tp::require(tp::in_temporary_storage(temp, {temp}));
        tp::require(tp::in_temporary_storage((root / L"EXISTS" / L"missing").wstring(), {temp}));
        tp::require(!tp::in_temporary_storage((root / L"exists-durable").wstring(), {temp}));
        cases += 3;
        auto durable = root / L"durable";
        tp::fs::create_directory(durable);
        const auto into_temp = durable / L"into-temp";
        const auto out_of_temp = (root / L"exists") / L"out-of-temp";
        // These disposable local junctions require no developer-mode symlink grant.
        auto junction = [](const tp::fs::path& link, const tp::fs::path& target) {
            const auto command = L"cmd /d /c mklink /J \"" + link.wstring() +
                                 L"\" \"" + target.wstring() + L"\" >nul";
            tp::require(_wsystem(command.c_str()) == 0);
        };
        junction(into_temp, root / L"exists");
        junction(out_of_temp, durable);
        tp::require(tp::in_temporary_storage((into_temp / L"missing").wstring(), {temp}));
        tp::require(tp::in_temporary_storage((out_of_temp / L"missing").wstring(), {temp}));
        tp::require(RemoveDirectoryW(into_temp.c_str()) != FALSE);
        tp::require(RemoveDirectoryW(out_of_temp.c_str()) != FALSE);
        tp::require(tp::lexical_install_path(L"\\\\?\\C:\\test/child/../leaf/") == L"C:\\test\\leaf");
        tp::require(tp::lexical_install_path(L"\\\\?\\UNC\\host\\share\\leaf") == L"\\\\host\\share\\leaf");
        const auto alt = (root / L"redirected").wstring();
        tp::require(SetEnvironmentVariableW(L"TEMP", alt.c_str()) != FALSE);
        tp::require(SetEnvironmentVariableW(L"TMP", temp.c_str()) != FALSE);
        tp::require(SetEnvironmentVariableW(L"LOCALAPPDATA", durable.c_str()) != FALSE);
        tp::require(SetEnvironmentVariableW(L"SystemRoot", root.c_str()) != FALSE);
        const auto temp_roots = tp::temporary_install_roots();
        for (const auto& expected : {alt, temp, (durable / L"Temp").wstring(), (root / L"Temp").wstring()})
            tp::require(std::find(temp_roots.begin(), temp_roots.end(), expected) != temp_roots.end());
        cases += 8;
        tp::verify_uninstall_directory((root / L"exists").wstring() + L"\\");
        ++cases;
        for (auto invalid : {root / L"missing", root.root_path(), tp::fs::path(L"relative")}) {
            bool rejected = false;
            try { tp::verify_uninstall_directory(invalid.wstring()); }
            catch (const tp::Failure&) { rejected = true; }
            tp::require(rejected);
            ++cases;
        }
        for (auto unknown : {root / L"missing.exe", root / L"exists"}) {
            bool rejected = false;
            try { tp::process_image(unknown.wstring()); }
            catch (const tp::Failure&) { rejected = true; }
            tp::require(rejected);
            ++cases;
        }
        auto original = tp::canonical((root / L"exists").wstring());
        auto different_case = (root / L"EXISTS").wstring();
        tp::require(original == tp::canonical(different_case));
        ++cases;
        tp::verify_requested_upgrade_target(different_case, (root / L"exists").wstring());
        tp::verify_requested_upgrade_target(L"", (root / L"exists").wstring());
        tp::verify_requested_upgrade_target((root / L"fresh").wstring(), L"");
        cases += 3;
        for (auto changed : {root / L"other", root / L"exists" / L"nested", root}) {
            bool rejected = false;
            try { tp::verify_requested_upgrade_target(changed.wstring(), (root / L"exists").wstring()); }
            catch (const tp::Failure&) { rejected = true; }
            tp::require(rejected);
            ++cases;
        }
        tp::require(tp::equal(original, tp::canonical((root / L"exists" / L".").wstring())));
        ++cases;
        auto future = tp::canonical((root / L"exists" / L"new" / L"child").wstring());
        tp::require(tp::contains(original, future));
        ++cases;
        tp::require(tp::empty_target((root / L"exists").wstring()));
        ++cases;
        tp::require(tp::empty_target((root / L"not-created").wstring()));
        ++cases;
        tp::require(!tp::empty_target(root.wstring()));
        ++cases;
        auto report = root / L"ownership.ini";
        auto unicode_path = root / L"\u96ea-\u03bb-\u0416";
        tp::fs::create_directories(unicode_path);
        const tp::wstring unicode = tp::canonical(unicode_path.wstring());
        tp::require(tp::contains(tp::canonical(root.wstring()), unicode));
        tp::require(unicode.find(L"\u96ea-\u03bb-\u0416") != tp::wstring::npos);
        ++cases;
        check(true, false, unicode, {{false, true, unicode, L"unicode-owner"}}, false);
        tp::write_result(report.c_str(), unicode);
        tp::require(tp::process_image(report.wstring()) == tp::canonical(report.wstring()));
        ++cases;
        wchar_t result[32768];
        tp::require(GetPrivateProfileStringW(L"ownership", L"target", L"", result, 32768, report.c_str()) == unicode.size());
        tp::require(unicode == result);
        ++cases;
        tp::require(!tp::canonical(root.root_path().wstring()).empty());
        ++cases;
        // CostFinalize supplies a trailing separator, including fresh targets.
        for (auto candidate : {root / L"exists", root / L"fresh-app", root / L"new" / L"child"}) {
            auto expected = tp::canonical(candidate.wstring());
            try {
                tp::require(expected == tp::canonical(candidate.wstring() + L"\\"));
            } catch (...) { throw std::runtime_error("trailing-separator canonicalization failed"); }
            ++cases;
        }
        tp::fs::remove_all(root);
        std::cout << cases << " ownership policy/path cases passed; registry discovery excluded\n";
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
