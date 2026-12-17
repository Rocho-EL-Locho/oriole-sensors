/* usf-server.c: run Google's USF server from libusf.so (stock vendor image) under qemu-aarch64.
 *
 * Raw messages arrive on stdin, the server's answers go to stdout, each as
 *   u32 length, u8 kind, bytes
 * Kind (input):
 *   0 = USF message to the server
 *   1 = only check whether the inner request (UsfMsgReq) carries a valid StartSamplingReq; answer kind 1: UsfErr (1 byte)
 *   2 = let Google's client ask for the server with this UUID; its outgoing bytes come back as kind 2,
 *       then kind 1: UsfErr (1 byte)
 *   3 = send this message through Google's UsfTransport::SendMsg (fragmentation!); outgoing bytes as kind 2, then kind 1
 * Kind (output): 0 = USF message from the server, 1 and 2 see above.
 * Build and start: see check.sh. No NDK: no headers, own start-up code, symbols taken directly from libusf.so/libc.so.
 */
typedef unsigned long size_t;
typedef unsigned char u8;
typedef unsigned int u32;
struct MsgDesc { size_t length; const void *data; u8 non_wakeup; };

/* start-up steps from usf::Init(), only those for server, registry, time and sensor list (usf::Init() itself blocks
 * outside the AoC in one of the remaining parts) */
extern int i0(long) __asm__("_ZN3usf10UsfStatMgr4InitEv");
extern int i1(long) __asm__("_ZN3usf14UsfTextDumpMgr4InitEv");
extern int i2(long) __asm__("_ZN3usf13UsfMemPoolMgr4InitEv");
extern int i3(long) __asm__("_ZN3usf16UsfFlatBufferMgr4InitEv");
extern int i4(long) __asm__("_ZN3usf12UsfThreadMgr4InitEv");
extern int i5(long) __asm__("_ZN3usf10UsfWorkMgr4InitEPNS_19UsfThreadAttributesE");
extern int i6(long) __asm__("_ZN3usf18UsfPreconditionMgr4InitEv");
extern int i7(long) __asm__("_ZN3usf13UsfStartupMgr4InitEv");
extern int i8(long) __asm__("_ZN3usf9UsfReqMgr4InitEv");
extern int i9(long) __asm__("_ZN3usf12UsfServerMgr4InitEv");
extern int i10(long) __asm__("_ZN3usf17UsfEventServerMgr4InitEv");
extern int i11(long) __asm__("_ZN3usf10UsfStatMgr10InitServerEv");
extern int i12(long) __asm__("_ZN3usf10UsfTimeMgr4InitEv");
extern int i13(long) __asm__("_ZN3usf14UsfRegistryMgr4InitEv");
extern int i14(long) __asm__("_ZN3usf15UsfTransportMgr4InitEv");
extern int i15(long) __asm__("_ZN3usf24UsfSampleEventChannelMgr4InitEv");
extern int i16(long) __asm__("_ZN3usf12UsfSensorMgr4InitENS_24UsfSensorMgrWorkerConfigE");
static const struct { int (*f)(long); const char *name; long arg; } steps[] = {
	{ i0, "UsfStatMgr::Init", 0 },
	{ i1, "UsfTextDumpMgr::Init", 0 },
	{ i2, "UsfMemPoolMgr::Init", 0 },
	{ i3, "UsfFlatBufferMgr::Init", 0 },
	{ i4, "UsfThreadMgr::Init", 0 },
	{ i5, "UsfWorkMgr::Init", 0 },
	{ i6, "UsfPreconditionMgr::Init", 0 },
	{ i7, "UsfStartupMgr::Init", 0 },
	{ i8, "UsfReqMgr::Init", 0 },
	{ i9, "UsfServerMgr::Init", 0 },
	{ i10, "UsfEventServerMgr::Init", 0 },
	{ i11, "UsfStatMgr::InitServer", 0 },
	{ i12, "UsfTimeMgr::Init", 0 },
	{ i13, "UsfRegistryMgr::Init", 0 },
	{ i14, "UsfTransportMgr::Init", 0 },
	{ i15, "UsfSampleEventChannelMgr::Init", 0 },
	{ i16, "UsfSensorMgr::Init", 1 },
};
extern int client_create(void **ref, int heap)
	__asm__("_ZN3usf26UsfLoopbackTransportClient6CreateEPN8refcount10reffed_ptrINS_18UsfTransportClientEEENS_11UsfHeapEnumE");
extern int client_connect(void *c) __asm__("_ZN3usf26UsfLoopbackTransportClient7ConnectEv");
extern void set_max(void *c, size_t n) __asm__("_ZN3usf26UsfLoopbackTransportClient13SetMaxMsgSizeEm");
extern int client_send(void *c, struct MsgDesc *d) __asm__("_ZN3usf26UsfLoopbackTransportClient14SendLimitedMsgEPNS_7MsgDescE");
extern int server_send(void *s, struct MsgDesc *d) __asm__("_ZN3usf26UsfLoopbackTransportServer14SendLimitedMsgEPNS_7MsgDescE");
extern int get_start(void *req, const void **msg)
	__asm__("_ZN3usf18UsfServerReqGetMsgEPNS_12UsfServerReqEPPKNS_22UsfMsgStartSamplingReqE");
extern int ask_server(void *c, const void *uuid, u32 *handle)
	__asm__("_ZN3usf18UsfClientGetServerEPNS_18UsfTransportClientEPKNS_7UsfUuidEPj");
extern int transport_send(void *c, struct MsgDesc *d) __asm__("_ZN3usf12UsfTransport7SendMsgEPNS_7MsgDescE");
extern int log_level __asm__("_ZN3usf9UsfLogMgr10log_level_E");

extern long read(int, void *, size_t), write(int, const void *, size_t);
extern void *malloc(size_t); extern void free(void *);
extern void *memcpy(void *, const void *, size_t);
extern int dprintf(int, const char *, ...);
extern void exit(int) __attribute__((noreturn));
extern int usleep(u32);
extern void __libc_init(void *, void (*)(void), int (*)(int, char **, char **), void *) __attribute__((noreturn));

/* The server part of libusf locks some mutexes twice. In the firmware they are recursive, in the Android library
 * (where this part never runs) they are plain std::mutex → self-deadlock. So switch them to recursive before the first
 * lock: bionic keeps the type in bits 14/15 of the first 16 bits, 0 = normal and free, 0x4000 = recursive and free. */
extern int pthread_mutex_lock(void *);
__attribute__((visibility("default"))) void mutex_lock(void *m) __asm__("_ZNSt3__15mutex4lockEv");
void mutex_lock(void *m)
{
	unsigned short normal = 0;
	__atomic_compare_exchange_n((unsigned short *)m, &normal, 0x4000, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
	pthread_mutex_lock(m);
}

/* in front of liblog: messages from libusf go to stderr instead of logd */
extern int vdprintf(int, const char *, __builtin_va_list);
__attribute__((visibility("default"))) int __android_log_print(int level, const char *tag, const char *fmt, ...)
{
	__builtin_va_list ap;
	dprintf(2, "[%d %s] ", level, tag);
	__builtin_va_start(ap, fmt); vdprintf(2, fmt, ap); __builtin_va_end(ap);
	return dprintf(2, "\n");
}

static int out(int kind, const void *d, size_t n)
{
	u8 *b = malloc(n + 5);
	u32 l = n;
	memcpy(b, &l, 4); b[4] = kind; memcpy(b + 5, d, n);
	long r = write(1, b, n + 5);		/* one write: answers from different threads stay whole */
	free(b);
	return r == (long)n + 5 ? 0 : 14;
}

static volatile int original;		/* 2: Google's client waits for the answer, 3: only capture */

static int server_out(void *s, struct MsgDesc *d)
{
	return original == 2 ? server_send(s, d) : out(0, d->data, d->length);
}

static int client_out(void *c, struct MsgDesc *d)
{
	out(2, d->data, d->length);
	return original == 2 ? client_send(c, d) : 0;
}

/* copy the vtable and replace the entry "old" with "new_" */
static void redirect(void **obj, void **vt, void *old, void *new_)
{
	int n = 0;
	memcpy(vt, *obj, 48 * sizeof(void *));
	for (int i = 0; i < 48; i++) if (vt[i] == old) { vt[i] = new_; n++; }
	if (n != 1) { dprintf(2, "SendLimitedMsg %d times in the vtable\n", n); exit(2); }
	*obj = vt;
}

static int read_all(void *p, size_t n)
{
	for (size_t i = 0; i < n;) {
		long r = read(0, (u8 *)p + i, n - i);
		if (r <= 0) return -1;
		i += r;
	}
	return 0;
}

static int main_(int argc, char **argv, char **envp)
{
	(void)argv; (void)envp;
	void *c = 0, *vt[48], *vtc[48];
	if (argc > 1) log_level = 1;
	int e = 0;
	for (u32 i = 0; !e && i < sizeof(steps) / sizeof(*steps); i++) {
		if (argc > 1) dprintf(2, "%s\n", steps[i].name);
		e = steps[i].f(steps[i].arg);
		if (e) dprintf(2, "%s = %d\n", steps[i].name, e);
	}
	if (!e) e = client_create(&c, 0);
	dprintf(2, "Client = %d %p\n", e, c);
	if (e) exit(1);
	if (!*(void **)((u8 *)c + 0x188)) dprintf(2, "Connect = %d\n", client_connect(c));
	redirect(*(void ***)((u8 *)c + 0x188), vt, (void *)server_send, (void *)server_out);
	redirect((void **)c, vtc, (void *)client_send, (void *)client_out);
	set_max(c, 0x3f4);			/* like EfwTransportClient: 1012 bytes per message */
	dprintf(2, "ready\n");
	for (;;) {
		struct { u32 l; u8 kind; } __attribute__((packed)) k;
		if (read_all(&k, 5)) break;
		u8 *d = malloc(k.l + 8);
		if (read_all(d, k.l)) break;
		if (k.kind == 1) {
			void *req[8] = { 0 }; const void *m = 0;
			req[3] = d + *(u32 *)d;		/* UsfServerReq +0x18 = UsfMsgReq */
			u8 r = get_start(req, &m);
			out(1, &r, 1);
		} else if (k.kind == 2 || k.kind == 3) {
			struct MsgDesc md = { k.l, d, 0 };
			u32 h = 0;
			original = k.kind;
			u8 r = k.kind == 2 ? ask_server(c, d, &h) : transport_send(c, &md);
			original = 0;
			out(1, &r, 1);
		} else {
			struct MsgDesc md = { k.l, d, 0 };
			client_send(c, &md);
		}
		free(d);
	}
	usleep(200000);
	exit(0);
}

static void *empty[2];
static void *const structors[8] = { empty, empty, empty, 0, 0, 0, 0, 0 };
__attribute__((used)) static void start(void *sp) { __libc_init(sp, 0, main_, (void *)structors); }
__asm__(".globl _start\n_start:\n mov x0, sp\n b start\n");
