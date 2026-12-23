/* Windowless DPAPI and game-start bridge for the native Linux launcher. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellapi.h>
#include <wincrypt.h>
#include <tlhelp32.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <wchar.h>
#include <fcntl.h>
#include <io.h>
#include <time.h>
#include "device_id.h"

static BYTE entropy_bytes[16] = {
    0xc8, 0x76, 0xf4, 0xae, 0x4c, 0x95, 0x2e, 0xfe,
    0xf2, 0xfa, 0x0f, 0x54, 0x19, 0xc0, 0x9c, 0x43
};

/* Append one argument to a Windows command line. Scuffle passes only plain
 * launch switches, so an argument containing a quote is rejected. */
static int append_argument(WCHAR *command, size_t capacity, const WCHAR *argument) {
    if (wcslen(argument) >= 1024 || wcschr(argument, L'"')) return 0;
    size_t used = wcslen(command);
    int quoted = wcschr(argument, L' ') != NULL;
    int written = swprintf(command + used, capacity - used, quoted ? L" \"%ls\"" : L" %ls", argument);
    return written >= 0;
}

/* Copy a printable ASCII wide argument into an ANSI buffer, such as a WoW account name. */
static int copy_ascii(const WCHAR *value, char *out, size_t limit) {
    size_t length = wcslen(value);
    if (!length || length > limit) return 0;
    for (size_t i = 0; i < length; i++) {
        if (value[i] < 32 || value[i] >= 127) return 0;
        out[i] = (char)value[i];
    }
    out[length] = '\0';
    return 1;
}

static int region_code(const char *value) {
    return strlen(value) == 2 && value[0] >= 'A' && value[0] <= 'Z' && value[1] >= 'A' && value[1] <= 'Z';
}

/* Whether this Wine session draws through its Wayland driver, by the name Wine
 * keeps for the desktop. Anything unknown counts as no. */
static int wayland_driver(void) {
    WCHAR guid[64], key[128], driver[64];
    DWORD size = sizeof(driver);
    ATOM name = (ATOM)(ULONG_PTR)GetPropW(GetDesktopWindow(), L"__wine_display_device_guid");
    if (!name || GlobalGetAtomNameW(name, guid, 64) != 36) return 0;
    if (swprintf(key, 128, L"System\\CurrentControlSet\\Control\\Video\\{%ls}\\0000", guid) < 0) return 0;
    if (RegGetValueW(HKEY_LOCAL_MACHINE, key, L"GraphicsDriver", RRF_RT_REG_SZ, NULL, driver, &size)) return 0;
    return _wcsicmp(driver, L"winewayland.drv") == 0;
}

typedef struct { DWORD pid; HWND game; long long area; int others; } window_search;

/* The largest window of the game, and how many windows other programs show.
 * Small ones are helpers, not something a user plays in. */
static BOOL CALLBACK look_at_window(HWND window, LPARAM data) {
    window_search *search = (window_search *)data;
    DWORD owner = 0;
    RECT rect;
    if (!IsWindowVisible(window) || IsIconic(window) || !IsWindowEnabled(window)) return TRUE;
    if (!GetWindowRect(window, &rect) || rect.right - rect.left < 200 || rect.bottom - rect.top < 200) return TRUE;
    if (!GetWindowThreadProcessId(window, &owner)) return TRUE;
    long long area = (long long)(rect.right - rect.left) * (rect.bottom - rect.top);
    if (owner != search->pid) search->others++;
    else if (area > search->area) { search->game = window; search->area = area; }
    return TRUE;
}

static window_search look_for_game(DWORD pid) {
    window_search search = {pid, NULL, 0, 0};
    EnumWindows(look_at_window, (LPARAM)&search);
    return search;
}

/* The active window, or NULL when none is, which Wine also calls the desktop. */
static HWND active_window(void) {
    HWND active = GetForegroundWindow();
    return active == GetDesktopWindow() ? NULL : active;
}

/* A window of this thread that never shows and is active now, if from still was
 * just before. Wine gives a new window the foreground when asked, and lets only
 * the program that has it pass it on. So this takes it without touching the
 * game's input. */
static HWND take_foreground(HWND from) {
    HWND window = CreateWindowExW(0, L"Static", L"", WS_POPUP, 0, 0, 0, 0, NULL, NULL, NULL, NULL);
    if (!window) return NULL;
    if (active_window() == from && SetForegroundWindow(window) && active_window() == window) return window;
    DestroyWindow(window);
    return NULL;
}

/* End such a window, with target active after it if nothing else is by now. This
 * thread reads no messages, so the window must not outlive the change. */
static BOOL pass_foreground(HWND window, HWND target) {
    BOOL passed = active_window() == window && SetForegroundWindow(target);
    DestroyWindow(window);
    return passed;
}

/* The game logs on only once its window has been the active one. A window that
 * opens where nobody sees it, such as on another workspace, never is under
 * Wine's Wayland driver, and the game waits until the user comes. So it gets
 * Wine's foreground for a moment. The compositor's focus stays where it is.
 * The X11 driver would pass the change on to the window manager.
 *
 * Runs in a thread of its own, which the launch never waits for. */
static DWORD WINAPI wake_window(void *data) {
    DWORD pid = (DWORD)(DWORD_PTR)data;
    window_search before = {0}, now = {0};
    DWORD_PTR answer;
    for (int i = 0; i < 600 && !before.game; i++) {
        Sleep(100);
        before = look_for_game(pid);
    }
    if (!before.game || !wayland_driver()) return 0;
    /* Every new window is active for an instant. One that opened in front of
     * the user is so again once the game has taken in that it has the focus. */
    if (!SendMessageTimeoutW(before.game, WM_NULL, 0, 0, SMTO_NORMAL, 60000, &answer)) return 0;
    Sleep(1000);
    now = look_for_game(pid);
    /* Another game's window may be the one the user is in, whatever Wine says. */
    if (now.game != before.game || now.others) return 0;
    HWND own = take_foreground(NULL);
    if (!own || !pass_foreground(own, now.game)) return 0;
    /* The game takes it when it next reads its messages. Then back to none, as
     * for any window the user is not in. */
    for (int i = 0; i < 6000 && !active_window(); i++) Sleep(5);
    own = take_foreground(now.game);
    if (own) pass_foreground(own, GetDesktopWindow());
    return 0;
}

/* Commit the protected game credential from token_file to the launch
 * registry key, start the game, acknowledge it in ack_file, and wait for it so
 * that UMU keeps tracking the game's runtime. game_account and region name the
 * WoW account to start with. Without them the game asks. */
static int launch_protected(const WCHAR *token_file, const WCHAR *ack_file, const char *game_account,
                            const char *region, const WCHAR *executable,
                            int argument_count, WCHAR **arguments) {
    BYTE buffer[8192];
    DWORD size;
    HKEY key = NULL;
    DATA_BLOB plain = {0}, entropy = {16, entropy_bytes};
    int result = 1;
    FILE *file = _wfopen(token_file, L"rb");
    if (!file) goto done;
    size = (DWORD)fread(buffer, 1, sizeof(buffer), file);
    int extra = fgetc(file) != EOF;
    fclose(file);
    if (!size || extra) goto done;
    DATA_BLOB protected = {size, buffer};
    if (!CryptUnprotectData(&protected, NULL, &entropy, NULL, NULL,
                           CRYPTPROTECT_UI_FORBIDDEN, &plain)) goto done;
    if (!plain.cbData || plain.cbData > 2048) goto done;
    for (DWORD i = 0; i < plain.cbData; i++)
        if (plain.pbData[i] < 32 || plain.pbData[i] >= 127) goto done;
    if (RegCreateKeyExA(HKEY_CURRENT_USER,
        "Software\\Blizzard Entertainment\\Battle.net\\Launch Options\\WoW", 0, NULL,
        0, KEY_QUERY_VALUE | KEY_SET_VALUE, NULL, &key, NULL)) goto done;
    /* Commit the freshly issued game credential and launch timestamp. The
     * locale settings are left as they are. */
    if (RegSetValueExA(key, "WEB_TOKEN", 0, REG_BINARY, buffer, size)) goto done;
    char timestamp[32];
    snprintf(timestamp, sizeof(timestamp), "%lld", (long long)time(NULL));
    if (RegSetValueExA(key, "ACCOUNT_TS", 0, REG_SZ, (BYTE *)timestamp,
                      (DWORD)strlen(timestamp) + 1)) goto done;
    /* The chosen WoW account goes beside the credential, as Battle.net writes
     * it. Without a choice the game asks, so one left from an earlier start
     * is removed. */
    if (game_account) {
        if (RegSetValueExA(key, "GAME_ACCOUNT", 0, REG_SZ, (const BYTE *)game_account,
                          (DWORD)strlen(game_account) + 1)) goto done;
        if (RegSetValueExA(key, "REGION", 0, REG_SZ, (const BYTE *)region,
                          (DWORD)strlen(region) + 1)) goto done;
    } else {
        LONG removed = RegDeleteValueA(key, "GAME_ACCOUNT");
        if (removed != ERROR_SUCCESS && removed != ERROR_FILE_NOT_FOUND) goto done;
    }
    if (RegFlushKey(key)) goto done;
    WCHAR game_path[32768], directory[32768], command[32768];
    if (wcslen(executable) >= 32000) goto done;
    wcscpy(game_path, executable);
    wcscpy(directory, game_path);
    WCHAR *separator = wcsrchr(directory, L'\\');
    if (!separator) goto done;
    *separator = 0;
    if (swprintf(command, 32768, L"\"%ls\"", game_path) < 0) goto done;
    for (int i = 0; i < argument_count; i++)
        if (!append_argument(command, 32768, arguments[i])) goto done;
    STARTUPINFOW startup = {.cb = sizeof(startup)};
    PROCESS_INFORMATION child = {0};
    SECURITY_ATTRIBUTES security = {.nLength = sizeof(security), .bInheritHandle = TRUE};
    HANDLE null_io = CreateFileW(L"NUL", GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE, &security, OPEN_EXISTING, 0, NULL);
    if (null_io == INVALID_HANDLE_VALUE) goto done;
    startup.dwFlags = STARTF_USESTDHANDLES;
    startup.hStdInput = startup.hStdOutput = startup.hStdError = null_io;
    SetHandleInformation(GetStdHandle(STD_INPUT_HANDLE), HANDLE_FLAG_INHERIT, 0);
    SetHandleInformation(GetStdHandle(STD_OUTPUT_HANDLE), HANDLE_FLAG_INHERIT, 0);
    SetHandleInformation(GetStdHandle(STD_ERROR_HANDLE), HANDLE_FLAG_INHERIT, 0);
    if (!CreateProcessW(game_path, command,
        NULL, NULL, TRUE, DETACHED_PROCESS, NULL, directory,
        &startup, &child)) { CloseHandle(null_io); goto done; }
    CloseHandle(null_io);
    file = _wfopen(ack_file, L"wbx");
    if (file) {
        fprintf(file, "{\"game_started\":true,\"windows_pid\":%lu}\n", child.dwProcessId);
        fclose(file);
    }
    /* Release all decrypted data and registry handles before waiting. */
    RegCloseKey(key); key = NULL;
    SecureZeroMemory(plain.pbData, plain.cbData); LocalFree(plain.pbData);
    plain.pbData = NULL;
    SecureZeroMemory(buffer, sizeof(buffer));
    HANDLE waker = CreateThread(NULL, 0, wake_window, (void *)(DWORD_PTR)child.dwProcessId, 0, NULL);
    if (waker) CloseHandle(waker);
    WaitForSingleObject(child.hProcess, INFINITE);
    /* What the game ended with, for Scuffle's log. Its launcher's own code says nothing about the game. */
    /* A windowed program's output reaches no log under Wine, so the code goes to a file beside the ack. */
    DWORD exit_code = 0;
    if (GetExitCodeProcess(child.hProcess, &exit_code)) {
        WCHAR exit_file[32768];
        if (swprintf(exit_file, 32768, L"%ls.exit", ack_file) >= 0) {
            FILE *exit_out = _wfopen(exit_file, L"wb");
            if (exit_out) {
                fprintf(exit_out, "scuffle-bridge: game exited with code 0x%08lx\n", (unsigned long)exit_code);
                fclose(exit_out);
            }
        }
    }
    CloseHandle(child.hThread);
    CloseHandle(child.hProcess);
    result = 0;
done:
    if (key) RegCloseKey(key);
    if (plain.pbData) { SecureZeroMemory(plain.pbData, plain.cbData); LocalFree(plain.pbData); }
    SecureZeroMemory(buffer, sizeof(buffer));
    if (result) fputs("Game credential handoff or process creation failed.\n", stderr);
    return result;
}

typedef struct { DWORD pid; int asked; } close_request;

static BOOL CALLBACK ask_window_to_close(HWND window, LPARAM data) {
    close_request *request = (close_request *)data;
    DWORD owner = 0;
    GetWindowThreadProcessId(window, &owner);
    if (owner == request->pid && IsWindowVisible(window) && !GetWindow(window, GW_OWNER)) {
        PostMessageW(window, WM_CLOSE, 0, 0);
        request->asked++;
    }
    return TRUE;
}

/* The volume and file index of a file, which stay the same whichever drive
 * letter Wine shows its path under. */
static int file_identity(const WCHAR *path, BY_HANDLE_FILE_INFORMATION *info) {
    HANDLE file = CreateFileW(path, FILE_READ_ATTRIBUTES, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              NULL, OPEN_EXISTING, 0, NULL);
    if (file == INVALID_HANDLE_VALUE) return 0;
    int ok = GetFileInformationByHandle(file, info) != 0;
    CloseHandle(file);
    return ok;
}

/* Close the processes started from executable, as the window's close button
 * does, or end them at once with force. Only that very file counts, since
 * several clients name their executable Wow.exe. Exit 0 when one was asked or
 * ended, 3 when one runs without a window to ask, and 4 when none runs. */
static int close_game(const WCHAR *executable, int force) {
    WCHAR found_path[32768];
    BY_HANDLE_FILE_INFORMATION target, found;
    if (!file_identity(executable, &target)) return 4;
    HANDLE snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snapshot == INVALID_HANDLE_VALUE) return 2;
    PROCESSENTRY32W entry = {.dwSize = sizeof(entry)};
    int running = 0, done = 0;
    for (BOOL more = Process32FirstW(snapshot, &entry); more; more = Process32NextW(snapshot, &entry)) {
        HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE,
                                     FALSE, entry.th32ProcessID);
        if (!process) continue;
        DWORD size = 32768;
        if (QueryFullProcessImageNameW(process, 0, found_path, &size) && file_identity(found_path, &found)
            && found.dwVolumeSerialNumber == target.dwVolumeSerialNumber
            && found.nFileIndexHigh == target.nFileIndexHigh && found.nFileIndexLow == target.nFileIndexLow) {
            running = 1;
            if (force) {
                done |= TerminateProcess(process, 1) != 0;
            } else {
                close_request request = {entry.th32ProcessID, 0};
                EnumWindows(ask_window_to_close, (LPARAM)&request);
                done |= request.asked > 0;
            }
        }
        CloseHandle(process);
    }
    CloseHandle(snapshot);
    return done ? 0 : running ? 3 : 4;
}

/* Write one WBC1 frame, or an empty WBC0 frame for a request that failed. */
static int write_frame(const void *data, DWORD size) {
    int ok = fwrite(size ? "WBC1" : "WBC0", 1, 4, stdout) == 4 && fwrite(&size, 1, 4, stdout) == 4
        && (!size || fwrite(data, 1, size, stdout) == size);
    return fflush(stdout) == 0 && ok;
}

/* Protect or unprotect one value and write the answer. */
static int answer_dpapi(int protect, BYTE *value, DWORD size, DWORD limit) {
    DATA_BLOB input = {size, value}, output = {0}, entropy = {16, entropy_bytes};
    BOOL ok = protect
        ? CryptProtectData(&input, NULL, &entropy, NULL, NULL, CRYPTPROTECT_UI_FORBIDDEN, &output)
        : CryptUnprotectData(&input, NULL, &entropy, NULL, NULL, CRYPTPROTECT_UI_FORBIDDEN, &output);
    int written = write_frame(output.pbData, ok && output.cbData <= limit ? output.cbData : 0);
    if (output.pbData) { SecureZeroMemory(output.pbData, output.cbData); LocalFree(output.pbData); }
    return written;
}

/* Answer requests until stdin closes, so a sign-in needs one start of Wine. A
 * request is a letter, the size of its value and the value: p protects at most
 * 32768 bytes, u unprotects at most 65536, which holds the cookies of a
 * browser session as well as a ticket, and d asks for the Device-Id. */
static int serve(void) {
    static BYTE buffer[65536];
    static char device[4096];
    int request, ok = 1;
    DWORD size;
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
    /* Unbuffered, so no copy of a ticket stays in the C library's own buffers. */
    setvbuf(stdin, NULL, _IONBF, 0);
    setvbuf(stdout, NULL, _IONBF, 0);
    while (ok && (request = fgetc(stdin)) != EOF) {
        if (fread(&size, 1, 4, stdin) != 4 || size > sizeof(buffer) || fread(buffer, 1, size, stdin) != size) {
            ok = 0;
        } else if (request == 'p' && size && size <= 32768) {
            ok = answer_dpapi(1, buffer, size, 65536);
        } else if (request == 'u' && size) {
            ok = answer_dpapi(0, buffer, size, 32768);
        } else if (request == 'd' && !size) {
            ok = write_frame(device, device_id_json(device, sizeof(device)) ? 0 : (DWORD)strlen(device));
        } else {
            ok = 0;
        }
        SecureZeroMemory(buffer, sizeof(buffer));
    }
    return !ok;
}

static int opted_in(void) {
    const char *value = getenv("WOW_BROKER_PIPE");
    return value && strcmp(value, "1") == 0;
}

int main(void) {
    /* Refuse accidental invocation outside the launcher's captured pipes. */
    if (!opted_in()) return 2;
    int argc = 0;
    WCHAR **argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (!argv) return 2;
    int code = 2;
    /* --launch-protected-file <token> <ack> [--game-account <name> <region>]
     *     <executable> [game arguments...] */
    if (argc >= 5 && wcscmp(argv[1], L"--launch-protected-file") == 0) {
        if (wcscmp(argv[4], L"--game-account") != 0) {
            code = launch_protected(argv[2], argv[3], NULL, NULL, argv[4], argc - 5, argv + 5);
        } else if (argc >= 8) {
            char game_account[65], region[8];
            if (copy_ascii(argv[5], game_account, 64) && copy_ascii(argv[6], region, 4) && region_code(region))
                code = launch_protected(argv[2], argv[3], game_account, region, argv[7], argc - 8, argv + 8);
        }
    } else if (argc == 3 && wcscmp(argv[1], L"--close-game") == 0) {
        /* --close-game <executable> [--force] */
        code = close_game(argv[2], 0);
    } else if (argc == 4 && wcscmp(argv[1], L"--close-game") == 0 && wcscmp(argv[3], L"--force") == 0) {
        code = close_game(argv[2], 1);
    } else if (argc == 2 && wcscmp(argv[1], L"--serve") == 0) {
        code = serve();
    }
    LocalFree(argv);
    return code;
}
