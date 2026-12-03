/* hostredirect.so — LD_PRELOAD shim that points the Genshin dispatch hostname at the local
 * security-file stand-in (127.0.0.1), so the client can be redirected WITHOUT a bwrap sandbox
 * (bwrap dropped the process's "input" group). Only the one hostname is touched.
 * Build: gcc -shared -fPIC -O2 -o hostredirect.so hostredirect.c -ldl  (Game.sh does this if missing) */
#define _GNU_SOURCE
#include <netdb.h>
#include <string.h>
#include <dlfcn.h>

static const char *TARGET = "dispatchosglobal.yuanshen.com";
static const char *LOCAL  = "127.0.0.1";

int getaddrinfo(const char *node, const char *service,
                const struct addrinfo *hints, struct addrinfo **res) {
    static int (*real)(const char*, const char*, const struct addrinfo*, struct addrinfo**);
    if (!real) real = dlsym(RTLD_NEXT, "getaddrinfo");
    if (node && strcasecmp(node, TARGET) == 0) node = LOCAL;
    return real(node, service, hints, res);
}

struct hostent *gethostbyname(const char *name) {
    static struct hostent *(*real)(const char*);
    if (!real) real = dlsym(RTLD_NEXT, "gethostbyname");
    if (name && strcasecmp(name, TARGET) == 0) name = LOCAL;
    return real(name);
}
