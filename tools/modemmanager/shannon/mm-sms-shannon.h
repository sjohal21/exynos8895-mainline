/* -*- Mode: C; tab-width: 4; indent-tabs-mode: nil; c-basic-offset: 4 -*- */
/* SPDX-License-Identifier: GPL-2.0-or-later */

#ifndef MM_SMS_SHANNON_H
#define MM_SMS_SHANNON_H

#include "mm-base-sms.h"

/* Where the texts kept by shannond are, for ModemManager. The CP only has
 * the SIM's storage ("SM"), so this one is never the CP's. */
#define MM_SHANNON_SMS_STORAGE MM_SMS_STORAGE_ME

#define MM_TYPE_SMS_SHANNON (mm_sms_shannon_get_type ())
G_DECLARE_FINAL_TYPE (MMSmsShannon, mm_sms_shannon, MM, SMS_SHANNON, MMBaseSms)

MMBaseSms *mm_sms_shannon_new (MMBaseModem *modem);

#endif /* MM_SMS_SHANNON_H */
