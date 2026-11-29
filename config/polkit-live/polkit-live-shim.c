/*
 * SmechOS live-session workaround: libsmechos-polkit-live.so
 *
 * Why this exists: KPMcore's helper (kpmcore_externalcommand) authorizes every
 * D-Bus call with PolkitQt1::Authority::checkAuthorization() and then waits in
 * a QEventLoop for the answer. polkit-qt delivers the answer through GLib's
 * main loop, which needs a Qt built with GLib support. This image's Qt has none
 * (no QEventDispatcherGlib), so the answer is never delivered, the helper never
 * replies, and Calamares' partition module waits forever ("Waiting for 1 module").
 *
 * What it does: answers polkit_authority_check_authorization() itself, from a
 * helper thread, with "authorized". The wrapper that preloads it
 * (/usr/libexec/kpmcore-helper-wrapper) only does so when the kernel command
 * line has boot=live, i.e. in the live installer session where the live user
 * already has passwordless root. Installed systems keep real polkit.
 *
 * Proper fix: build Qt with -glib. Remove this file then.
 *
 * SPDX-License-Identifier: MIT
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <pthread.h>
#include <stdlib.h>
#include <unistd.h>

typedef void (*GAsyncReadyCallback)(void *source, void *res, void *user_data);

struct job {
    void *authority;
    GAsyncReadyCallback cb;
    void *user_data;
    void *res;
};

static void *deliver(void *p)
{
    struct job *j = p;
    usleep(30000); /* let the caller reach QEventLoop::exec() first */
    j->cb(j->authority, j->res, j->user_data);
    free(j);
    return NULL;
}

void polkit_authority_check_authorization(void *authority, void *subject, const char *action_id,
                                          void *details, int flags, void *cancellable,
                                          GAsyncReadyCallback cb, void *user_data)
{
    (void)subject; (void)action_id; (void)details; (void)flags; (void)cancellable;
    void *(*obj_new)(unsigned long, const char *, ...) = dlsym(RTLD_DEFAULT, "g_object_new");
    struct job *j = calloc(1, sizeof *j);
    if (!j || !obj_new || !cb)
        return;
    j->authority = authority;
    j->cb = cb;
    j->user_data = user_data;
    j->res = obj_new((20UL << 2) /* G_TYPE_OBJECT */, NULL);
    pthread_t t;
    if (pthread_create(&t, NULL, deliver, j) == 0)
        pthread_detach(t);
    else
        free(j);
}

void *polkit_authority_check_authorization_finish(void *authority, void *res, void **error)
{
    (void)authority; (void)res; (void)error;
    void *(*result_new)(int, int, void *) = dlsym(RTLD_DEFAULT, "polkit_authorization_result_new");
    return result_new ? result_new(1 /* authorized */, 0 /* not a challenge */, NULL) : NULL;
}
