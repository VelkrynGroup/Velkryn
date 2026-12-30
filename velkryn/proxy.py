import asyncio
import socket

TARGET_HOST = "127.0.0.1"
TARGET_PORT = 4430
SOCKS_VERSION = 5

BUFSIZE = 1024 * 1024
SOCKBUF = 4 * 1024 * 1024


def _tune(sock):
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKBUF)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKBUF)
    except OSError:
        pass


async def recv_exact(loop, sock, n):
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        r = await loop.sock_recv_into(sock, view[got:])
        if r == 0:
            raise ConnectionError("EOF")
        got += r
    return bytes(buf)


async def pipe(loop, a, b):
    async def copy(src, dst):
        buf = bytearray(BUFSIZE)
        view = memoryview(buf)
        try:
            while True:
                try:
                    n = await loop.sock_recv_into(src, view)
                except (ConnectionError, OSError):
                    return
                if n == 0:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    return
                try:
                    await loop.sock_sendall(dst, view[:n])
                except (ConnectionError, OSError):
                    return
        except asyncio.CancelledError:
            raise

    await asyncio.gather(copy(a, b), copy(b, a))


async def handle_client(loop, client):
    remote = None
    try:
        _tune(client)

        header = await recv_exact(loop, client, 2)
        if header[0] != SOCKS_VERSION:
            return
        await recv_exact(loop, client, header[1])
        await loop.sock_sendall(client, bytes([SOCKS_VERSION, 0x00]))

        req = await recv_exact(loop, client, 4)
        ver, cmd, _, atyp = req
        if ver != SOCKS_VERSION or cmd != 0x01:
            await loop.sock_sendall(
                client, bytes([SOCKS_VERSION, 0x07, 0, 1, 0, 0, 0, 0, 0, 0])
            )
            return

        if atyp == 0x01:
            await recv_exact(loop, client, 4)
        elif atyp == 0x03:
            length = (await recv_exact(loop, client, 1))[0]
            await recv_exact(loop, client, length)
        elif atyp == 0x04:
            await recv_exact(loop, client, 16)
        else:
            return
        await recv_exact(loop, client, 2)

        remote = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        remote.setblocking(False)
        _tune(remote)
        try:
            await loop.sock_connect(remote, (TARGET_HOST, TARGET_PORT))
        except Exception as e:
            print(f"[!] connect {TARGET_HOST}:{TARGET_PORT}: {e}")
            await loop.sock_sendall(
                client, bytes([SOCKS_VERSION, 0x05, 0, 1, 0, 0, 0, 0, 0, 0])
            )
            return

        await loop.sock_sendall(
            client, bytes([SOCKS_VERSION, 0, 0, 1, 0, 0, 0, 0, 0, 0])
        )

        await pipe(loop, client, remote)

    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    except Exception as e:
        print(f"[!] handler: {e}")
    finally:
        for s in (client, remote):
            if s is None:
                continue
            try:
                s.close()
            except Exception:
                pass


async def main(host="127.0.0.1", port=1080):
    loop = asyncio.get_running_loop()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(1024)
    srv.setblocking(False)

    print(f"[+] SOCKS5 {host}:{port} -> {TARGET_HOST}:{TARGET_PORT}")

    tasks = set()
    while True:
        try:
            client, _ = await loop.sock_accept(srv)
        except OSError:
            continue
        client.setblocking(False)
        t = asyncio.create_task(handle_client(loop, client))
        tasks.add(t)
        t.add_done_callback(tasks.discard)


if __name__ == "__main__":
    try:
        import uvloop
        uvloop.install()
        print("[+] uvloop включён")
    except ImportError:
        print("[i] uvloop не установлен — будет в 2–3× медленнее")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[+] Остановлено")
