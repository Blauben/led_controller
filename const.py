config_template = """led_mac: "" # The ble mac address for the LED strip
gatt_char_uuid: "0000fff3-0000-1000-8000-00805f9b34fb" # The attr field for transmitting ble commands
connection_timeout_sec: 30 # The timeout for looking for the LED strip with address led_mac
connection_retries: 50 # How often to repeat connections if the device has been successfully discovered before
bt_restart_after_failures: 3 # Restart the windows bluetooth service after this many failed connects in a row (needs admin and --allow-ble-restart, 0 = off)
"""
