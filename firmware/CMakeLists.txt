cmake_minimum_required(VERSION 3.20.0)

find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(rando_sense_firmware)

target_sources(app PRIVATE src/main.c src/imu.c src/status_led.c src/vibration.c)
