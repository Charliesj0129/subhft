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
