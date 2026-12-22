#ifndef DEVICE_ID_H
#define DEVICE_ID_H

#include <stddef.h>

/* Initialize a missing identity and write the prefix's 23-field Device-Id JSON to out. 0 on success. */
int device_id_json(char *out, size_t capacity);

#endif
