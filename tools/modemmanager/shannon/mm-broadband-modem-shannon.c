/* -*- Mode: C; tab-width: 4; indent-tabs-mode: nil; c-basic-offset: 4 -*- */
/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Samsung Shannon modems on Exynos SoCs: a 3GPP AT command set with a few
 * gaps. ATZ is answered with "+CME ERROR: 100" and ATH without a call with
 * "+CME ERROR: 3", which make the generic enabling and voice support check
 * fail. Calls work with ATD, ATA and +CHUP, but ATD answers "CLIR:255"
 * before its OK, the CP sends a bare "CONNECT" when a call connects, and
 * +CLCC fails until a call is active and then reports it with the wrong
 * direction and mode. The call list comes from the Samsung IPC call status
 * messages instead, through shannond.
 *
 * Received texts also come over IPC, not through the SIM's storage or
 * +CMTI. shannond keeps them and confirms them to the network. It also sends
 * texts: +CMGS gets no answer, and the AT port is dead after it.
 *
 * Mobile data runs over the Samsung IPC channel (contexts activated with
 * +CGACT are not routed to the rmnet interfaces), see mm-bearer-shannon.c.
 */

#include <config.h>

#include <gio/gio.h>
#include <gio/gunixsocketaddress.h>

#include "ModemManager.h"
#include "mm-log-object.h"
#include "mm-port-serial-at.h"
#include "mm-iface-modem.h"
#include "mm-iface-modem-messaging.h"
#include "mm-iface-modem-voice.h"
#include "mm-base-call.h"
#include "mm-bearer-shannon.h"
#include "mm-shannond.h"
#include "mm-sms-list.h"
#include "mm-sms-part-3gpp.h"
#include "mm-sms-shannon.h"
#include "mm-modem-helpers.h"
#include "mm-broadband-modem-shannon.h"

static void iface_modem_init (MMIfaceModemInterface *iface);
static void iface_modem_voice_init (MMIfaceModemVoiceInterface *iface);
static void iface_modem_messaging_init (MMIfaceModemMessagingInterface *iface);

G_DEFINE_TYPE_EXTENDED (MMBroadbandModemShannon, mm_broadband_modem_shannon, MM_TYPE_BROADBAND_MODEM, 0,
                        G_IMPLEMENT_INTERFACE (MM_TYPE_IFACE_MODEM, iface_modem_init)
                        G_IMPLEMENT_INTERFACE (MM_TYPE_IFACE_MODEM_VOICE, iface_modem_voice_init)
                        G_IMPLEMENT_INTERFACE (MM_TYPE_IFACE_MODEM_MESSAGING, iface_modem_messaging_init))

static MMIfaceModemInterface          *iface_modem_parent;
static MMIfaceModemMessagingInterface *iface_modem_messaging_parent;

/*****************************************************************************/
/* Ports: drop the CP's extra lines */

static void
setup_ports (MMBroadbandModem *self)
{
    g_autoptr(GRegex)  clir = NULL;
    g_autoptr(GRegex)  connect = NULL;
    MMPortSerialAt    *ports[2];
    guint              i;

    MM_BROADBAND_MODEM_CLASS (mm_broadband_modem_shannon_parent_class)->setup_ports (self);

    /* the CLIR setting used, in the response to ATD */
    clir = g_regex_new ("\\r\\nCLIR:\\s*\\d+\\r\\n",
                        G_REGEX_RAW | G_REGEX_OPTIMIZE, 0, NULL);
    /* a call connected */
    connect = g_regex_new ("\\r\\nCONNECT\\r\\n",
                           G_REGEX_RAW | G_REGEX_OPTIMIZE, 0, NULL);
    ports[0] = mm_base_modem_peek_port_primary (MM_BASE_MODEM (self));
    ports[1] = mm_base_modem_peek_port_secondary (MM_BASE_MODEM (self));
    for (i = 0; i < G_N_ELEMENTS (ports); i++) {
        if (!ports[i])
            continue;
        mm_port_serial_at_add_unsolicited_msg_handler (ports[i], clir,
                                                       NULL, NULL, NULL);
        mm_port_serial_at_add_unsolicited_msg_handler (ports[i], connect,
                                                       NULL, NULL, NULL);
    }
}

/*****************************************************************************/
/* Enabling: no ATZ, the CP rejects it */

static gboolean
enabling_modem_init_finish (MMBroadbandModem  *self,
                            GAsyncResult      *res,
                            GError           **error)
{
    return g_task_propagate_boolean (G_TASK (res), error);
}

static void
enabling_modem_init (MMBroadbandModem    *self,
                     GAsyncReadyCallback  callback,
                     gpointer             user_data)
{
    GTask *task;

    task = g_task_new (self, NULL, callback, user_data);
    g_task_return_boolean (task, TRUE);
    g_object_unref (task);
}

/*****************************************************************************/
/* Capabilities: 2G, 3G and LTE (the generic checks find no LTE) */

#define SHANNON_CAPABILITIES (MM_MODEM_CAPABILITY_GSM_UMTS | MM_MODEM_CAPABILITY_LTE)

static GArray *
load_supported_capabilities_finish (MMIfaceModem  *self,
                                    GAsyncResult  *res,
                                    GError       **error)
{
    return g_task_propagate_pointer (G_TASK (res), error);
}

static void
load_supported_capabilities (MMIfaceModem        *self,
                             GAsyncReadyCallback  callback,
                             gpointer             user_data)
{
    MMModemCapability  caps = SHANNON_CAPABILITIES;
    GArray            *supported;
    GTask             *task;

    supported = g_array_sized_new (FALSE, FALSE, sizeof (MMModemCapability), 1);
    g_array_append_val (supported, caps);
    task = g_task_new (self, NULL, callback, user_data);
    g_task_return_pointer (task, supported, (GDestroyNotify) g_array_unref);
    g_object_unref (task);
}

static MMModemCapability
load_current_capabilities_finish (MMIfaceModem  *self,
                                  GAsyncResult  *res,
                                  GError       **error)
{
    GError *inner_error = NULL;
    gssize  value;

    value = g_task_propagate_int (G_TASK (res), &inner_error);
    if (inner_error) {
        g_propagate_error (error, inner_error);
        return MM_MODEM_CAPABILITY_NONE;
    }
    return (MMModemCapability) value;
}

static void
load_current_capabilities (MMIfaceModem        *self,
                           GAsyncReadyCallback  callback,
                           gpointer             user_data)
{
    GTask *task;

    task = g_task_new (self, NULL, callback, user_data);
    g_task_return_int (task, SHANNON_CAPABILITIES);
    g_object_unref (task);
}

/*****************************************************************************/
/* Bearers: through shannond */

static MMBaseBearer *
create_bearer_finish (MMIfaceModem  *self,
                      GAsyncResult  *res,
                      GError       **error)
{
    return g_task_propagate_pointer (G_TASK (res), error);
}

static void
create_bearer (MMIfaceModem        *self,
               MMBearerProperties  *properties,
               GAsyncReadyCallback  callback,
               gpointer             user_data)
{
    GTask *task;

    task = g_task_new (self, NULL, callback, user_data);
    g_task_return_pointer (task,
                           mm_bearer_shannon_new (MM_BASE_MODEM (self), properties),
                           g_object_unref);
    g_object_unref (task);
}

/*****************************************************************************/
/* Voice: supported, with +CLCC call state updates */

static gboolean
voice_check_support_finish (MMIfaceModemVoice  *self,
                            GAsyncResult       *res,
                            GError            **error)
{
    return g_task_propagate_boolean (G_TASK (res), error);
}

static void
voice_check_support (MMIfaceModemVoice   *self,
                     GAsyncReadyCallback  callback,
                     gpointer             user_data)
{
    GTask *task;

    task = g_task_new (self, NULL, callback, user_data);
    g_task_return_boolean (task, TRUE);
    g_object_unref (task);
}

/* shannond "calls": one "<id> <in|out> <state>" line per call */
static void
load_call_list_thread (GTask        *task,
                       gpointer      source,
                       gpointer      task_data,
                       GCancellable *cancellable)
{
    static const struct {
        const gchar *name;
        MMCallState  state;
    } states[] = {
        { "dialing",   MM_CALL_STATE_DIALING },
        { "alerting",  MM_CALL_STATE_RINGING_OUT },
        { "incoming",  MM_CALL_STATE_RINGING_IN },
        { "connected", MM_CALL_STATE_ACTIVE },
    };
    g_autofree gchar *reply = NULL;
    g_auto(GStrv)     lines = NULL;
    GList            *list = NULL;
    GError           *error = NULL;
    guint             i, j;

    reply = mm_shannond_request ("calls", &error);
    if (!reply) {
        g_task_return_error (task, error);
        return;
    }
    lines = g_strsplit (reply, "\n", -1);
    for (i = 0; lines[i]; i++) {
        g_auto(GStrv)  words = g_strsplit (g_strstrip (lines[i]), " ", -1);
        MMCallInfo    *info;
        guint64        id;

        if (g_strv_length (words) < 3 ||
            !g_ascii_string_to_unsigned (words[0], 10, 1, G_MAXUINT, &id, NULL))
            continue;
        for (j = 0; j < G_N_ELEMENTS (states); j++)
            if (!g_strcmp0 (words[2], states[j].name))
                break;
        if (j == G_N_ELEMENTS (states))
            continue;

        info = g_slice_new0 (MMCallInfo);
        info->index = id;
        info->direction = g_strcmp0 (words[1], "in") ?
                          MM_CALL_DIRECTION_OUTGOING : MM_CALL_DIRECTION_INCOMING;
        info->state = states[j].state;
        list = g_list_append (list, info);
    }
    g_task_return_pointer (task, list, (GDestroyNotify) mm_3gpp_call_info_list_free);
}

static gboolean
voice_load_call_list_finish (MMIfaceModemVoice  *self,
                             GAsyncResult       *res,
                             GList             **call_info_list,
                             GError            **error)
{
    GError *inner_error = NULL;
    GList  *list;

    list = g_task_propagate_pointer (G_TASK (res), &inner_error);
    if (inner_error) {
        g_propagate_error (error, inner_error);
        return FALSE;
    }
    *call_info_list = list;
    return TRUE;
}

static void
voice_load_call_list (MMIfaceModemVoice   *self,
                      GAsyncReadyCallback  callback,
                      gpointer             user_data)
{
    GTask *task;

    task = g_task_new (self, NULL, callback, user_data);
    g_task_run_in_thread (task, load_call_list_thread);
    g_object_unref (task);
}

static MMBaseCall *
voice_create_call (MMIfaceModemVoice *self,
                   MMCallDirection    direction,
                   const gchar       *number)
{
    return mm_base_call_new (MM_BASE_MODEM (self),
                             direction,
                             number,
                             TRUE,  /* skip incoming timeout */
                             TRUE,  /* dialing->ringing supported */
                             TRUE); /* ringing->active supported */
}

/*****************************************************************************/
/* Messaging: received texts are with shannond */

#define SMS_WATCH_RETRY_SECS 5

/* shannond "sms list": one "<id> <PDU>" line per text, or per part of one */
static void
sms_list_thread (GTask        *task,
                 gpointer      source,
                 gpointer      task_data,
                 GCancellable *cancellable)
{
    GError *error = NULL;
    gchar  *reply;

    reply = mm_shannond_request ("sms list", &error);
    if (!reply)
        g_task_return_error (task, error);
    else
        g_task_return_pointer (task, reply, g_free);
}

static void
sms_list_ready (MMBroadbandModemShannon *self,
                GAsyncResult            *res,
                gpointer                 user_data)
{
    g_autoptr(MMSmsList)  list = NULL;
    g_autoptr(GError)     error = NULL;
    g_autofree gchar     *reply = NULL;
    g_auto(GStrv)         lines = NULL;
    guint                 i;

    reply = g_task_propagate_pointer (G_TASK (res), &error);
    if (!reply) {
        mm_obj_warn (self, "couldn't list the received texts: %s", error->message);
        return;
    }
    g_object_get (self, MM_IFACE_MODEM_MESSAGING_SMS_LIST, &list, NULL);
    if (!list)
        return;

    lines = g_strsplit (reply, "\n", -1);
    for (i = 0; lines[i]; i++) {
        g_auto(GStrv)      words = g_strsplit (lines[i], " ", 2);
        g_autoptr(GError)  part_error = NULL;
        MMSmsPart         *part;
        guint64            id;

        if (g_strv_length (words) != 2 ||
            !g_ascii_string_to_unsigned (words[0], 10, 1, G_MAXUINT - 1, &id, NULL) ||
            mm_sms_list_has_part (list, MM_SHANNON_SMS_STORAGE, id))
            continue;
        part = mm_sms_part_3gpp_new_from_pdu (id, words[1], self, &part_error);
        if (!part) {
            mm_obj_warn (self, "couldn't parse received text %u: %s", (guint) id, part_error->message);
            continue;
        }
        mm_iface_modem_messaging_take_part (MM_IFACE_MODEM_MESSAGING (self), part,
                                            MM_SMS_STATE_RECEIVED, MM_SHANNON_SMS_STORAGE);
    }
}

static void
sms_list_update (MMBroadbandModemShannon *self)
{
    GTask *task;

    task = g_task_new (self, NULL, (GAsyncReadyCallback) sms_list_ready, NULL);
    g_task_run_in_thread (task, sms_list_thread);
    g_object_unref (task);
}

/* shannond "sms watch": a line at once and after every new text */
typedef struct {
    GWeakRef           modem;
    GCancellable      *cancellable;
    GSocketConnection *connection;
    GDataInputStream  *input;
} SmsWatch;

static void sms_watch_connect (SmsWatch *watch);

static void
sms_watch_free (SmsWatch *watch)
{
    g_weak_ref_clear (&watch->modem);
    g_clear_object (&watch->input);
    g_clear_object (&watch->connection);
    g_object_unref (watch->cancellable);
    g_slice_free (SmsWatch, watch);
}

static gboolean
sms_watch_retry (SmsWatch *watch)
{
    if (g_cancellable_is_cancelled (watch->cancellable))
        sms_watch_free (watch);
    else
        sms_watch_connect (watch);
    return G_SOURCE_REMOVE;
}

static void
sms_watch_lost (SmsWatch     *watch,
                const GError *error)
{
    g_autoptr(MMBroadbandModemShannon) self = NULL;

    self = g_weak_ref_get (&watch->modem);
    if (!self || g_cancellable_is_cancelled (watch->cancellable)) {
        sms_watch_free (watch);
        return;
    }
    mm_obj_dbg (self, "not connected to shannond for new texts: %s",
                error ? error->message : "connection closed");
    g_clear_object (&watch->input);
    g_clear_object (&watch->connection);
    g_timeout_add_seconds (SMS_WATCH_RETRY_SECS, (GSourceFunc) sms_watch_retry, watch);
}

static void
sms_watch_line_ready (GDataInputStream *input,
                      GAsyncResult     *res,
                      SmsWatch         *watch)
{
    g_autoptr(MMBroadbandModemShannon)  self = NULL;
    g_autoptr(GError)                   error = NULL;
    g_autofree gchar                   *line = NULL;

    line = g_data_input_stream_read_line_finish (input, res, NULL, &error);
    self = g_weak_ref_get (&watch->modem);
    if (!line || !self || g_cancellable_is_cancelled (watch->cancellable)) {
        sms_watch_lost (watch, error);
        return;
    }
    if (!g_strcmp0 (line, "sms"))
        sms_list_update (self);
    g_data_input_stream_read_line_async (input, G_PRIORITY_DEFAULT, watch->cancellable,
                                         (GAsyncReadyCallback) sms_watch_line_ready, watch);
}

static void
sms_watch_connect_ready (GSocketClient *client,
                         GAsyncResult  *res,
                         SmsWatch      *watch)
{
    static const gchar command[] = "sms watch\n";
    g_autoptr(GError)  error = NULL;

    watch->connection = g_socket_client_connect_finish (client, res, &error);
    /* a few bytes on a new local socket: doesn't block */
    if (!watch->connection ||
        !g_output_stream_write_all (g_io_stream_get_output_stream (G_IO_STREAM (watch->connection)),
                                    command, sizeof (command) - 1, NULL,
                                    watch->cancellable, &error)) {
        sms_watch_lost (watch, error);
        return;
    }
    watch->input = g_data_input_stream_new (g_io_stream_get_input_stream (G_IO_STREAM (watch->connection)));
    g_data_input_stream_read_line_async (watch->input, G_PRIORITY_DEFAULT, watch->cancellable,
                                         (GAsyncReadyCallback) sms_watch_line_ready, watch);
}

static void
sms_watch_connect (SmsWatch *watch)
{
    g_autoptr(GSocketClient)  client = NULL;
    g_autoptr(GSocketAddress) address = NULL;

    client = g_socket_client_new ();
    address = g_unix_socket_address_new (MM_SHANNOND_SOCKET);
    g_socket_client_connect_async (client, G_SOCKET_CONNECTABLE (address), watch->cancellable,
                                   (GAsyncReadyCallback) sms_watch_connect_ready, watch);
}

static void
sms_watch_stop (MMBroadbandModemShannon *self)
{
    if (self->sms_watch)
        g_cancellable_cancel (self->sms_watch);
    g_clear_object (&self->sms_watch);
}

static void
sms_watch_start (MMBroadbandModemShannon *self)
{
    SmsWatch *watch;

    sms_watch_stop (self);
    self->sms_watch = g_cancellable_new ();
    watch = g_slice_new0 (SmsWatch);
    g_weak_ref_init (&watch->modem, self);
    watch->cancellable = g_object_ref (self->sms_watch);
    sms_watch_connect (watch);
}

/* The first line of the watch loads the texts shannond already has, so the
 * initial list stays the CP's own (the SIM's). */
static void
messaging_setup_unsolicited_events (MMIfaceModemMessaging *self,
                                    GAsyncReadyCallback    callback,
                                    gpointer               user_data)
{
    sms_watch_start (MM_BROADBAND_MODEM_SHANNON (self));
    iface_modem_messaging_parent->setup_unsolicited_events (self, callback, user_data);
}

static void
messaging_cleanup_unsolicited_events (MMIfaceModemMessaging *self,
                                      GAsyncReadyCallback    callback,
                                      gpointer               user_data)
{
    sms_watch_stop (MM_BROADBAND_MODEM_SHANNON (self));
    iface_modem_messaging_parent->cleanup_unsolicited_events (self, callback, user_data);
}

static MMBaseSms *
messaging_create_sms (MMIfaceModemMessaging *self)
{
    return mm_sms_shannon_new (MM_BASE_MODEM (self));
}

/*****************************************************************************/

MMBroadbandModemShannon *
mm_broadband_modem_shannon_new (const gchar  *device,
                                const gchar  *physdev,
                                const gchar **drivers,
                                const gchar  *plugin,
                                guint16       vendor_id,
                                guint16       product_id)
{
    return g_object_new (MM_TYPE_BROADBAND_MODEM_SHANNON,
                         MM_BASE_MODEM_DEVICE, device,
                         MM_BASE_MODEM_PHYSDEV, physdev,
                         MM_BASE_MODEM_DRIVERS, drivers,
                         MM_BASE_MODEM_PLUGIN, plugin,
                         MM_BASE_MODEM_VENDOR_ID, vendor_id,
                         MM_BASE_MODEM_PRODUCT_ID, product_id,
                         MM_BASE_MODEM_DATA_NET_SUPPORTED, TRUE,
                         MM_BASE_MODEM_DATA_TTY_SUPPORTED, FALSE,
                         NULL);
}

static void
mm_broadband_modem_shannon_init (MMBroadbandModemShannon *self)
{
}

static void
dispose (GObject *object)
{
    sms_watch_stop (MM_BROADBAND_MODEM_SHANNON (object));
    G_OBJECT_CLASS (mm_broadband_modem_shannon_parent_class)->dispose (object);
}

static void
iface_modem_init (MMIfaceModemInterface *iface)
{
    iface_modem_parent = g_type_interface_peek_parent (iface);

    iface->load_supported_capabilities = load_supported_capabilities;
    iface->load_supported_capabilities_finish = load_supported_capabilities_finish;
    iface->load_current_capabilities = load_current_capabilities;
    iface->load_current_capabilities_finish = load_current_capabilities_finish;
    iface->create_bearer = create_bearer;
    iface->create_bearer_finish = create_bearer_finish;
}

static void
iface_modem_voice_init (MMIfaceModemVoiceInterface *iface)
{
    iface->check_support = voice_check_support;
    iface->check_support_finish = voice_check_support_finish;
    iface->create_call = voice_create_call;
    iface->load_call_list = voice_load_call_list;
    iface->load_call_list_finish = voice_load_call_list_finish;
}

static void
iface_modem_messaging_init (MMIfaceModemMessagingInterface *iface)
{
    iface_modem_messaging_parent = g_type_interface_peek_parent (iface);

    iface->setup_unsolicited_events = messaging_setup_unsolicited_events;
    iface->cleanup_unsolicited_events = messaging_cleanup_unsolicited_events;
    iface->create_sms = messaging_create_sms;
}

static void
mm_broadband_modem_shannon_class_init (MMBroadbandModemShannonClass *klass)
{
    MMBroadbandModemClass *broadband_modem_class = MM_BROADBAND_MODEM_CLASS (klass);

    G_OBJECT_CLASS (klass)->dispose = dispose;

    broadband_modem_class->setup_ports = setup_ports;
    broadband_modem_class->enabling_modem_init = enabling_modem_init;
    broadband_modem_class->enabling_modem_init_finish = enabling_modem_init_finish;
}
