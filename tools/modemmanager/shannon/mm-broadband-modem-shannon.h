/* -*- Mode: C; tab-width: 4; indent-tabs-mode: nil; c-basic-offset: 4 -*- */
/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * Samsung Shannon modems on Exynos SoCs (samsung-shannon driver): the AT
 * channel of the shared memory interface, as a WWAN AT port.
 */

#ifndef MM_BROADBAND_MODEM_SHANNON_H
#define MM_BROADBAND_MODEM_SHANNON_H

#include "mm-broadband-modem.h"

#define MM_TYPE_BROADBAND_MODEM_SHANNON            (mm_broadband_modem_shannon_get_type ())
#define MM_BROADBAND_MODEM_SHANNON(obj)            (G_TYPE_CHECK_INSTANCE_CAST ((obj), MM_TYPE_BROADBAND_MODEM_SHANNON, MMBroadbandModemShannon))
#define MM_BROADBAND_MODEM_SHANNON_CLASS(klass)    (G_TYPE_CHECK_CLASS_CAST ((klass),  MM_TYPE_BROADBAND_MODEM_SHANNON, MMBroadbandModemShannonClass))
#define MM_IS_BROADBAND_MODEM_SHANNON(obj)         (G_TYPE_CHECK_INSTANCE_TYPE ((obj), MM_TYPE_BROADBAND_MODEM_SHANNON))
#define MM_IS_BROADBAND_MODEM_SHANNON_CLASS(klass) (G_TYPE_CHECK_CLASS_TYPE ((klass),  MM_TYPE_BROADBAND_MODEM_SHANNON))
#define MM_BROADBAND_MODEM_SHANNON_GET_CLASS(obj)  (G_TYPE_INSTANCE_GET_CLASS ((obj),  MM_TYPE_BROADBAND_MODEM_SHANNON, MMBroadbandModemShannonClass))

typedef struct _MMBroadbandModemShannon MMBroadbandModemShannon;
typedef struct _MMBroadbandModemShannonClass MMBroadbandModemShannonClass;

struct _MMBroadbandModemShannon {
    MMBroadbandModem  parent;
    /*< private >*/
    GCancellable     *sms_watch;
};

struct _MMBroadbandModemShannonClass {
    MMBroadbandModemClass parent;
};

GType mm_broadband_modem_shannon_get_type (void);
G_DEFINE_AUTOPTR_CLEANUP_FUNC (MMBroadbandModemShannon, g_object_unref)

MMBroadbandModemShannon *mm_broadband_modem_shannon_new (const gchar  *device,
                                                         const gchar  *physdev,
                                                         const gchar **drivers,
                                                         const gchar  *plugin,
                                                         guint16       vendor_id,
                                                         guint16       product_id);

#endif /* MM_BROADBAND_MODEM_SHANNON_H */
