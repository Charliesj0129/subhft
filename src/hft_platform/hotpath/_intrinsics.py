"""LLVM intrinsics the kernels need and numba does not expose.

The ring cursors are shared between two threads that both run with the GIL
released, so a plain load in a polling loop may be hoisted by LLVM. Acquire
loads and release stores keep the slot writes ordered before the cursor
publish on any architecture, and on x86 they compile to plain moves.
"""

from __future__ import annotations

from typing import Any

from llvmlite import ir
from numba import njit, types
from numba.core import cgutils
from numba.extending import intrinsic

LEAF: dict[str, Any] = {"cache": True, "nogil": True, "_nrt": False, "error_model": "numpy"}
"""njit options of a kernel that allocates nothing and divides only by values it has checked.

numba counts references on array views (a row, a slice) with atomic adds, tens of cycles each, unless its pruning pass
can prove them redundant, which it cannot across branches. A kernel that only borrows its caller's arrays needs none of
them: _nrt=False leaves them out, and makes the compiler refuse an allocation. The numpy error model drops the
division-by-zero raise paths.
"""


BORROW: dict[str, Any] = {"cache": True, "nogil": True, "_nrt": False}
"""LEAF for a kernel that keeps Python's division errors."""


@intrinsic
def rdtsc(typingctx):
    sig = types.int64()

    def codegen(context, builder, signature, args):
        fnty = ir.FunctionType(ir.IntType(64), [])
        fn = cgutils.get_or_insert_function(builder.module, fnty, "llvm.readcyclecounter")
        return builder.call(fn, [])

    return sig, codegen


@intrinsic
def cpu_relax(typingctx):
    sig = types.void()

    def codegen(context, builder, signature, args):
        fnty = ir.FunctionType(ir.VoidType(), [])
        fn = cgutils.get_or_insert_function(builder.module, fnty, "llvm.x86.sse2.pause")
        builder.call(fn, [])
        return context.get_dummy_value()

    return sig, codegen


@intrinsic
def prefetch(typingctx, arr, idx, write):
    """Ask for the cache line of arr[idx] now; the literal write is 1 for a line to be stored to, else 0.

    A hint only: it never faults and changes no value.
    """
    if not isinstance(arr, types.Array) or arr.dtype != types.int64 or arr.ndim != 1:
        return None
    if not isinstance(write, types.IntegerLiteral):
        return None
    sig = types.void(arr, idx, write)

    def codegen(context, builder, signature, args):
        aty = signature.args[0]
        ary = context.make_array(aty)(context, builder, args[0])
        i = context.cast(builder, args[1], signature.args[1], types.intp)
        ptr = cgutils.get_item_pointer(context, builder, aty, ary, [i], wraparound=False)
        i32 = ir.IntType(32)
        raw = builder.bitcast(ptr, cgutils.voidptr_t)
        fnty = ir.FunctionType(ir.VoidType(), [cgutils.voidptr_t, i32, i32, i32])
        fn = cgutils.get_or_insert_function(builder.module, fnty, "llvm.prefetch.p0")
        builder.call(fn, [raw, i32(int(write.literal_value)), i32(3), i32(1)])
        return context.get_dummy_value()

    return sig, codegen


@intrinsic
def load_acquire(typingctx, arr, idx):
    if not isinstance(arr, types.Array) or arr.dtype != types.int64 or arr.ndim != 1:
        return None
    sig = types.int64(arr, idx)

    def codegen(context, builder, signature, args):
        aty = signature.args[0]
        ary = context.make_array(aty)(context, builder, args[0])
        i = context.cast(builder, args[1], signature.args[1], types.intp)
        ptr = cgutils.get_item_pointer(context, builder, aty, ary, [i], wraparound=False)
        return builder.load_atomic(ptr, ordering="acquire", align=8)

    return sig, codegen


@intrinsic
def store_release(typingctx, arr, idx, val):
    if not isinstance(arr, types.Array) or arr.dtype != types.int64 or arr.ndim != 1:
        return None
    sig = types.void(arr, idx, val)

    def codegen(context, builder, signature, args):
        aty = signature.args[0]
        ary = context.make_array(aty)(context, builder, args[0])
        i = context.cast(builder, args[1], signature.args[1], types.intp)
        v = context.cast(builder, args[2], signature.args[2], types.int64)
        ptr = cgutils.get_item_pointer(context, builder, aty, ary, [i], wraparound=False)
        builder.store_atomic(v, ptr, ordering="release", align=8)
        return context.get_dummy_value()

    return sig, codegen


@intrinsic
def atomic_max(typingctx, arr, idx, val):
    """Raise arr[idx] to at least val in one atomic read-modify-write; return the previous value.

    Signed max with acquire-release ordering (lock cmpxchg loop on x86), so a
    concurrent plain store can never be lost between a read and a write.
    """
    if not isinstance(arr, types.Array) or arr.dtype != types.int64 or arr.ndim != 1:
        return None
    sig = types.int64(arr, idx, val)

    def codegen(context, builder, signature, args):
        aty = signature.args[0]
        ary = context.make_array(aty)(context, builder, args[0])
        i = context.cast(builder, args[1], signature.args[1], types.intp)
        v = context.cast(builder, args[2], signature.args[2], types.int64)
        ptr = cgutils.get_item_pointer(context, builder, aty, ary, [i], wraparound=False)
        return builder.atomic_rmw("max", ptr, v, "acq_rel")

    return sig, codegen


@intrinsic
def mul_overflows(typingctx, a, b):
    """True when the exact product a * b of two int64 does not fit an int64 (llvm.smul.with.overflow).

    For positive a and b this is the same test as a > INT64_MAX // b, without the division (about 23 cycles).
    """
    if not isinstance(a, types.Integer) or not isinstance(b, types.Integer):
        return None
    sig = types.boolean(types.int64, types.int64)

    def codegen(context, builder, signature, args):
        i64 = ir.IntType(64)
        x = context.cast(builder, args[0], signature.args[0], types.int64)
        y = context.cast(builder, args[1], signature.args[1], types.int64)
        fnty = ir.FunctionType(ir.LiteralStructType([i64, ir.IntType(1)]), [i64, i64])
        fn = cgutils.get_or_insert_function(builder.module, fnty, "llvm.smul.with.overflow.i64")
        res = builder.call(fn, [x, y])
        return builder.extract_value(res, 1)

    return sig, codegen


def _fence(ordering: str) -> Any:
    @intrinsic
    def fence(typingctx):
        sig = types.void()

        def codegen(context, builder, signature, args):
            builder.fence(ordering)
            return context.get_dummy_value()

        return sig, codegen

    return fence


fence_acquire = _fence("acquire")
fence_release = _fence("release")


@njit(cache=True)
def read_tsc() -> int:
    return rdtsc()
