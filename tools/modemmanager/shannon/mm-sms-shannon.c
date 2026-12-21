/* -*- Mode: C; tab-width: 4; indent-tabs-mode: nil; c-basic-offset: 4 -*- */
/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Texts of Samsung Shannon modems. shannond sends them, and keeps the
 * received ones, which are deleted there; everything else is the generic AT
 * implementation.
 */

#include <config.h>

#include <stdio.h>

#include "ModemManager.h"
#include "mm-errors-types.h"
#include "mm-shannond.h"
#include "mm-sms-part-3gpp.h"
#include "mm-sms-shannon.h"

struct _MMSmsShannon {
    MMBaseSms parent;
};

G_DEFINE_TYPE (MMSmsShannon, mm_sms_shannon, MM_TYPE_BASE_SMS)

/*****************************************************************************/
/* Send: shannond "sms send" for each part, answered when the network has */

/* longer than shannond's own limits for one text */
#define SMS_SEND_TIMEOUT_SECS 160

typedef struct {
    GPtrArray *commands;
    GArray    *references;
} SmsSendContext;

static void
sms_send_context_free (SmsSendContext *ctx)
{
    g_ptr_array_unref (ctx->commands);
    g_array_unref (ctx->references);
    g_slice_free (SmsSendContext, ctx);
}

static gboolean
sms_send_finish (MMBaseSms     *self,
                 GAsyncResult  *res,
                 GError       **error)
{
    SmsSendContext *ctx;
    GList          *l;
    guint           i;

    if (!g_task_propagate_boolean (G_TASK (res), error))
        return FALSE;

    ctx = g_task_get_task_data (G_TASK (res));
    for (l = mm_base_sms_get_parts (self), i = 0; l && i < ctx->references->len; l = g_list_next (l), i++)
        mm_sms_part_set_message_reference ((MMSmsPart *) l->data,
                                           g_array_index (ctx->references, guint, i));
    return TRUE;
}

static void
sms_send_thread (GTask          *task,
                 gpointer        source,
                 SmsSendContext *ctx,
                 GCancellable   *cancellable)
{
    guint i;

    for (i = 0; i < ctx->commands->len; i++) {
        g_autofree gchar *reply = NULL;
        GError           *error = NULL;
        guint             reference;

        reply = mm_shannond_request_full (g_ptr_array_index (ctx->commands, i), SMS_SEND_TIMEOUT_SECS, &error);
        if (!reply) {
            g_task_return_error (task, error);
            return;
        }
        if (sscanf (reply, "ok %u", &reference) != 1) {
            g_task_return_new_error (task, MM_CORE_ERROR, MM_CORE_ERROR_FAILED,
                                     "couldn't send part %u of %u: %s",
                                     i + 1, ctx->commands->len, reply);
            return;
        }
        g_array_append_val (ctx->references, reference);
    }
    g_task_return_boolean (task, TRUE);
}

static void
sms_send (MMBaseSms           *self,
          GAsyncReadyCallback  callback,
          gpointer             user_data)
{
    SmsSendContext *ctx;
    GTask          *task;
    GList          *l;

    task = g_task_new (self, NULL, callback, user_data);
    ctx = g_slice_new0 (SmsSendContext);
    ctx->commands = g_ptr_array_new_with_free_func (g_free);
    ctx->references = g_array_new (FALSE, FALSE, sizeof (guint));
    g_task_set_task_data (task, ctx, (GDestroyNotify) sms_send_context_free);

    for (l = mm_base_sms_get_parts (self); l; l = g_list_next (l)) {
        g_autofree guint8 *pdu = NULL;
        g_autofree gchar  *hex = NULL;
        GError            *error = NULL;
        guint              len = 0;
        guint              msgstart = 0;

        /* starts with the SMSC address, or 0 for the SIM's */
        pdu = mm_sms_part_3gpp_get_submit_pdu ((MMSmsPart *) l->data, &len, &msgstart, self, &error);
        if (!pdu) {
            g_task_return_error (task, error);
            g_object_unref (task);
            return;
        }
        hex = mm_utils_bin2hexstr (pdu, len);
        g_ptr_array_add (ctx->commands, g_strdup_printf ("sms send %s", hex));
    }
    g_task_run_in_thread (task, (GTaskThreadFunc) sms_send_thread);
    g_object_unref (task);
}

/*****************************************************************************/
/* Delete */

static gboolean
sms_delete_finish (MMBaseSms     *self,
                   GAsyncResult  *res,
                   GError       **error)
{
    return g_task_propagate_boolean (G_TASK (res), error);
}

static void
parent_delete_ready (MMBaseSms    *self,
                     GAsyncResult *res,
                     GTask        *task)
{
    GError *error = NULL;

    if (!MM_BASE_SMS_CLASS (mm_sms_shannon_parent_class)->delete_finish (self, res, &error))
        g_task_return_error (task, error);
    else
        g_task_return_boolean (task, TRUE);
    g_object_unref (task);
}

static void
sms_delete_thread (GTask        *task,
                   gpointer      source,
                   gpointer      command,
                   GCancellable *cancellable)
{
    g_autofree gchar *reply = NULL;
    GError           *error = NULL;

    reply = mm_shannond_request (command, &error);
    if (!reply)
        g_task_return_error (task, error);
    else if (g_strcmp0 (reply, "ok"))
        g_task_return_new_error (task, MM_CORE_ERROR, MM_CORE_ERROR_FAILED,
                                 "shannond couldn't delete the SMS: %s", reply);
    else
        g_task_return_boolean (task, TRUE);
}

static void
sms_delete (MMBaseSms           *self,
            GAsyncReadyCallback  callback,
            gpointer             user_data)
{
    GString *command;
    GTask   *task;
    GList   *l;

    task = g_task_new (self, NULL, callback, user_data);

    if (mm_base_sms_get_storage (self) != MM_SHANNON_SMS_STORAGE) {
        MM_BASE_SMS_CLASS (mm_sms_shannon_parent_class)->delete (
            self, (GAsyncReadyCallback) parent_delete_ready, task);
        return;
    }

    command = g_string_new ("sms delete");
    for (l = mm_base_sms_get_parts (self); l; l = g_list_next (l)) {
        guint index = mm_sms_part_get_index ((MMSmsPart *) l->data);

        if (index != SMS_PART_INVALID_INDEX)
            g_string_append_printf (command, " %u", index);
    }
    g_task_set_task_data (task, g_string_free (command, FALSE), g_free);
    g_task_run_in_thread (task, sms_delete_thread);
    g_object_unref (task);
}

/*****************************************************************************/

MMBaseSms *
mm_sms_shannon_new (MMBaseModem *modem)
{
    return MM_BASE_SMS (g_object_new (MM_TYPE_SMS_SHANNON,
                                      MM_BASE_SMS_MODEM, modem,
                                      NULL));
}

static void
mm_sms_shannon_init (MMSmsShannon *self)
{
}

static void
mm_sms_shannon_class_init (MMSmsShannonClass *klass)
{
    MMBaseSmsClass *base_sms_class = MM_BASE_SMS_CLASS (klass);

    base_sms_class->send = sms_send;
    base_sms_class->send_finish = sms_send_finish;
    base_sms_class->delete = sms_delete;
    base_sms_class->delete_finish = sms_delete_finish;
}
