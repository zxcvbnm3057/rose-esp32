# This file was automatically generated for projects
# without default 'CMakeLists.txt' file.

idf_component_register(SRCS main.c tcp_server.c audio_dispatcher.c send_task.c heartbeat_task.c wake_word.c
                       REQUIRES esp_wifi esp_event esp_netif esp_timer mdns esp_driver_gpio esp_driver_i2s esp-sr)
