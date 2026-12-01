"""Run the portable release's LuaJIT DLL in its own process on Windows."""

import ctypes as c
import os
import sys
from pathlib import Path


def main() -> int:
    runtime = Path.cwd()
    script = Path(__file__).with_name("worker.lua").read_bytes()
    with os.add_dll_directory(str(runtime)):
        lua = c.CDLL(str(runtime / "lua51.dll"))
        lua.luaL_newstate.restype = c.c_void_p
        lua.luaL_openlibs.argtypes = [c.c_void_p]
        lua.luaL_loadbuffer.argtypes = [c.c_void_p, c.c_char_p, c.c_size_t, c.c_char_p]
        lua.lua_pcall.argtypes = [c.c_void_p, c.c_int, c.c_int, c.c_int]
        lua.lua_tolstring.argtypes = [c.c_void_p, c.c_int, c.c_void_p]
        lua.lua_tolstring.restype = c.c_char_p
        lua.lua_close.argtypes = [c.c_void_p]
        state = lua.luaL_newstate()
        if not state:
            return 1
        try:
            lua.luaL_openlibs(state)
            status = lua.luaL_loadbuffer(state, script, len(script), b"@advisor/worker.lua")
            if not status:
                status = lua.lua_pcall(state, 0, 0, 0)
            if status:
                print(
                    (lua.lua_tolstring(state, -1, None) or b"LuaJIT failed").decode(errors="replace"),
                    file=sys.stderr,
                )
            return status
        finally:
            lua.lua_close(state)


if __name__ == "__main__":
    raise SystemExit(main())
