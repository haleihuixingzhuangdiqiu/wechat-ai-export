// ARM64 sret (x8) ABI trampolines for calling wechat.dylib C++ methods cleanly.
.text
.align 4

// void WXHLCallSret0(void* sret_out, void* fn)
.globl _WXHLCallSret0
_WXHLCallSret0:
    mov x8, x0
    br  x1

// void WXHLCallSret1(void* a0, void* sret_out, void* fn)
.globl _WXHLCallSret1
_WXHLCallSret1:
    mov x8, x1
    br  x2

// void WXHLCallSret2(void* a0, void* a1, void* sret_out, void* fn)
.globl _WXHLCallSret2
_WXHLCallSret2:
    mov x8, x2
    br  x3

// void WXHLCallSret3(void* a0, void* a1, void* a2, void* sret_out, void* fn)
.globl _WXHLCallSret3
_WXHLCallSret3:
    mov x8, x3
    br  x4

// void WXHLCallSret4(void* a0, void* a1, void* a2, void* a3, void* sret_out, void* fn)
.globl _WXHLCallSret4
_WXHLCallSret4:
    mov x8, x4
    br  x5

// void WXHLCallSret5(void* a0, void* a1, void* a2, void* a3, void* a4, void* sret_out, void* fn)
.globl _WXHLCallSret5
_WXHLCallSret5:
    mov x8, x5
    br  x6
