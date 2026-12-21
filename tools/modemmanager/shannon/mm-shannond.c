/* -*- Mode: C; tab-width: 4; indent-tabs-mode: nil; c-basic-offset: 4 -*- */
/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Requests to shannond, the daemon that owns the Samsung IPC channel of the
 * CP: one command line on its control socket, a reply ended by "\n.\n".
 * Blocking: call from a thread.
 */

#include <config.h>

#include <errno.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

#include "ModemManager.h"
#include "mm-errors-types.h"
#include "mm-shannond.h"

/* send one command line, return the reply (shannond ends it with "\n.\n") */
gchar *
mm_shannond_request_full (const gchar  *command,
                          guint         timeout_secs,
                          GError      **error)
{
    struct sockaddr_un  addr = { .sun_family = AF_UNIX };
    struct timeval      timeout = { .tv_sec = timeout_secs };
    g_autoptr(GString)  reply = NULL;
    g_autofree gchar   *line = NULL;
    gchar               buf[512];
    gssize              n;
    gsize               done = 0;
    int                 fd;

    g_strlcpy (addr.sun_path, MM_SHANNOND_SOCKET, sizeof (addr.sun_path));
    fd = socket (AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0 || connect (fd, (struct sockaddr *) &addr, sizeof (addr)) < 0) {
        g_set_error (error, MM_CORE_ERROR, MM_CORE_ERROR_FAILED,
                     "cannot reach shannond at %s: %s", MM_SHANNOND_SOCKET, g_strerror (errno));
        if (fd >= 0)
            close (fd);
        return NULL;
    }
    setsockopt (fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof (timeout));

    line = g_strdup_printf ("%s\n", command);
    while (done < strlen (line)) {
        n = write (fd, line + done, strlen (line) - done);
        if (n <= 0) {
            g_set_error (error, MM_CORE_ERROR, MM_CORE_ERROR_FAILED,
                         "shannond write: %s", g_strerror (errno));
            close (fd);
            return NULL;
        }
        done += n;
    }

    reply = g_string_new (NULL);
    while (!g_str_has_suffix (reply->str, "\n.\n")) {
        n = read (fd, buf, sizeof (buf));
        if (n <= 0) {
            g_set_error (error, MM_CORE_ERROR, MM_CORE_ERROR_FAILED,
                         "shannond reply to '%s': %s", command,
                         n < 0 ? g_strerror (errno) : "connection closed");
            close (fd);
            return NULL;
        }
        g_string_append_len (reply, buf, n);
    }
    close (fd);
    g_string_truncate (reply, reply->len - 3);
    return g_string_free (g_steal_pointer (&reply), FALSE);
}

gchar *
mm_shannond_request (const gchar  *command,
                     GError      **error)
{
    return mm_shannond_request_full (command, 10, error);
}
