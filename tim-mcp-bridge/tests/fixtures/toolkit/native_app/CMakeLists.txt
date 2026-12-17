cmake_minimum_required(VERSION 3.16)
project(native_app C)

set(CMAKE_RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}")

add_executable(native_app main.c)

enable_testing()
add_test(NAME native_app_output COMMAND native_app)
