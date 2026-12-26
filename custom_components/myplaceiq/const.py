DOMAIN = "myplaceiq"
CONF_HOST = "host"
CONF_PORT = "port"
CONF_CLIENT_ID = "client_id"
CONF_CLIENT_SECRET = "client_secret"
CONF_POLL_INTERVAL = "poll_interval"
# Option: passively log every hub message to /config/myplaceiq_log.jsonl (rawlog.py)
CONF_RAW_LOG = "raw_message_log"

# Second credential pair for the persistent push listener connection, kept
# deliberately separate from CONF_CLIENT_ID/CONF_CLIENT_SECRET (which remain
# used only for polling and commands via MyPlaceIQ.send_command()).
CONF_LISTENER_CLIENT_ID = "listener_client_id"
CONF_LISTENER_CLIENT_SECRET = "listener_client_secret"

# Bus event fired when a temperature sensor's physical button is pressed.
# event_data: entry_id, sensor_id, sensor_name, zone_id, zone_name,
#             is_double_press, pressed_at (ms epoch)
EVENT_BUTTON_PRESSED = "myplaceiq_button_pressed"

# EventEntity event_type values fired on the per-sensor event entity
EVENT_TYPE_SINGLE_PRESS = "single_press"
EVENT_TYPE_DOUBLE_PRESS = "double_press"
