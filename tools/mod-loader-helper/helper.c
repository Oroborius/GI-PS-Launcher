/*
 * gipsl-modloader.exe - starts the 3DMigoto/XXMI mod loader for a running game.
 *
 * Loads XXMI's 3dmloader.dll, asks it to load the mod importer's d3d11.dll into the game
 * process (HookLibrary + WaitForInjection, the same calls the XXMI Launcher makes), then
 * stays alive for the whole session: the loader is released when this process exits.
 *
 * Environment:
 *   GIPSL_LOADER_DLL   full path of 3dmloader.dll
 *   GIPSL_IMPORTER_DLL full path of the importer's d3d11.dll
 *   GIPSL_GAME_EXE     game executable name (default GenshinImpact.exe)
 *
 * Exit codes: 2 loader DLL missing, 3 entry point missing, 4 HookLibrary failed,
 * 5 the game never picked the loader up. Built without the C runtime (see build.sh).
 * License: MIT, part of GI-PS-Launcher.
 */
typedef void *HANDLE;
typedef unsigned long DWORD;
typedef unsigned short WCHAR;
#define WINAPI __attribute__((ms_abi))

extern WINAPI void *LoadLibraryW(const WCHAR *);
extern WINAPI void *GetProcAddress(void *, const char *);
extern WINAPI void Sleep(DWORD);
extern WINAPI void ExitProcess(unsigned);
extern WINAPI DWORD GetEnvironmentVariableW(const WCHAR *, WCHAR *, DWORD);
extern WINAPI int WriteFile(HANDLE, const void *, DWORD, DWORD *, void *);
extern WINAPI HANDLE GetStdHandle(DWORD);

typedef int (WINAPI *hook_fn)(const WCHAR *, void **, void **);
typedef int (WINAPI *wait_fn)(const WCHAR *, const WCHAR *, int);

static void say(const char *s) {
    DWORD n = 0, w;
    while (s[n]) n++;
    WriteFile(GetStdHandle((DWORD)-11), s, n, &w, 0);
}

static void say_num(const char *label, int v) {
    char b[16];
    int i = 15;
    unsigned u = v < 0 ? (unsigned)-v : (unsigned)v;
    b[i] = 0;
    do { b[--i] = (char)('0' + u % 10); u /= 10; } while (u);
    if (v < 0) b[--i] = '-';
    say(label); say(b + i); say("\n");
}

static void getenv_w(const char *name, WCHAR *out, DWORD size, const char *fallback) {
    WCHAR wname[64];
    int i = 0;
    for (; name[i] && i < 63; i++) wname[i] = (WCHAR)name[i];
    wname[i] = 0;
    if (!GetEnvironmentVariableW(wname, out, size)) {
        for (i = 0; fallback[i] && i < (int)size - 1; i++) out[i] = (WCHAR)fallback[i];
        out[i] = 0;
    }
}

static WCHAR loader[1024], importer[1024], game[260];

void mainCRTStartup(void) {
    getenv_w("GIPSL_LOADER_DLL", loader, 1024, "");
    getenv_w("GIPSL_IMPORTER_DLL", importer, 1024, "");
    getenv_w("GIPSL_GAME_EXE", game, 260, "GenshinImpact.exe");

    void *lib = LoadLibraryW(loader);
    if (!lib) { say("mod loader: cannot load 3dmloader.dll\n"); ExitProcess(2); }
    hook_fn hook = (hook_fn)GetProcAddress(lib, "HookLibrary");
    wait_fn wait = (wait_fn)GetProcAddress(lib, "WaitForInjection");
    if (!hook || !wait) { say("mod loader: 3dmloader.dll lacks its entry points\n"); ExitProcess(3); }

    void *hhook = 0, *mutex = 0;
    int r = hook(importer, &hhook, &mutex);
    if (r != 0) { say_num("mod loader: HookLibrary failed: ", r); ExitProcess(4); }

    for (int tries = 0; tries < 120; tries++) {          /* about 10 minutes */
        r = wait(importer, game, 5);
        if (r == 0) {
            say("mod loader: active in the game\n");
            for (;;) Sleep(1000);                       /* keep the loader alive */
        }
    }
    say_num("mod loader: the game did not pick the loader up: ", r);
    ExitProcess(5);
}
