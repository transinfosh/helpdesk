<template>
  <Teleport to="body">
    <dialog
      ref="dialog"
      :aria-label="__('Image preview')"
      aria-modal="true"
      class="image-lightbox fixed inset-0 m-0 h-full max-h-none w-full max-w-none overflow-hidden border-0 p-0"
      @cancel.prevent="close"
      @keydown.stop="onKeydown"
    >
      <div v-if="current" class="flex h-full min-h-0 flex-col">
        <div class="flex flex-wrap items-center justify-end gap-1 px-3 py-2">
          <span
            v-if="images.length > 1"
            :aria-label="__('{0} of {1}', index + 1, images.length)"
            aria-live="polite"
            class="me-auto px-2 text-sm tabular-nums"
            >{{ index + 1 }} / {{ images.length }}</span
          >
          <button
            v-if="images.length > 1"
            type="button"
            class="control"
            :aria-label="__('Previous image')"
            :title="__('Previous image')"
            @click="move(-1)"
          >
            <LucideChevronLeft class="size-5" />
          </button>
          <button
            v-if="images.length > 1"
            type="button"
            class="control"
            :aria-label="__('Next image')"
            :title="__('Next image')"
            @click="move(1)"
          >
            <LucideChevronRight class="size-5" />
          </button>
          <button
            type="button"
            class="control"
            :aria-label="__('Zoom out')"
            :title="__('Zoom out')"
            :disabled="state !== 'ready' || scale === MIN_SCALE"
            @click="zoom(scale / 1.25)"
          >
            <LucideMinus class="size-5" />
          </button>
          <button
            type="button"
            class="control px-2 text-sm tabular-nums"
            :aria-label="__('Reset zoom')"
            :title="__('Reset zoom')"
            :disabled="state !== 'ready'"
            @click="resetTransform"
          >
            {{ Math.round(scale * 100) }}%
          </button>
          <button
            type="button"
            class="control"
            :aria-label="__('Zoom in')"
            :title="__('Zoom in')"
            :disabled="state !== 'ready' || scale === MAX_SCALE"
            @click="zoom(scale * 1.25)"
          >
            <LucidePlus class="size-5" />
          </button>
          <a
            v-if="webUrl"
            class="control"
            :aria-label="__('Open in new tab')"
            :title="__('Open in new tab')"
            :href="webUrl"
            target="_blank"
            rel="noopener noreferrer"
            ><LucideExternalLink class="size-5"
          /></a>
          <a
            v-if="webUrl && current.filename"
            class="control"
            :aria-label="__('Download')"
            :title="__('Download')"
            :href="webUrl"
            :download="current.filename"
            ><LucideDownload class="size-5"
          /></a>
          <button
            ref="closeButton"
            type="button"
            class="control"
            :aria-label="__('Close')"
            :title="__('Close')"
            @click="close"
          >
            <LucideX class="size-5" />
          </button>
        </div>
        <div
          ref="stage"
          class="relative flex min-h-0 flex-1 touch-none select-none items-center justify-center overflow-hidden overscroll-contain"
          @pointerdown="startPointer"
          @pointermove="movePointer"
          @pointerup="endPointer"
          @pointercancel="pointer = null"
          @wheel.prevent="wheelZoom"
        >
          <span
            v-if="state === 'loading'"
            role="status"
            class="pointer-events-none absolute"
          >
            {{ __("Loading image…") }}
          </span>
          <span
            v-else-if="state === 'error'"
            role="status"
            class="pointer-events-none absolute"
          >
            {{ __("Could not load the image") }}
          </span>
          <img
            v-if="current.src && state !== 'error'"
            :key="index"
            ref="image"
            :src="current.src"
            :alt="current.alt || __('Image preview')"
            referrerpolicy="no-referrer"
            draggable="false"
            class="block max-h-full max-w-full shrink-0 object-contain"
            :class="[
              state === 'loading' && 'invisible',
              scale > 1
                ? 'cursor-grab active:cursor-grabbing'
                : 'cursor-zoom-in',
            ]"
            :style="{ transform: `translate(${x}px, ${y}px) scale(${scale})` }"
            @load="state = 'ready'"
            @error="state = 'error'"
            @dblclick="toggleZoom"
          />
        </div>
      </div>
    </dialog>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch, watchEffect } from "vue";
import LucideChevronLeft from "~icons/lucide/chevron-left";
import LucideChevronRight from "~icons/lucide/chevron-right";
import LucideDownload from "~icons/lucide/download";
import LucideExternalLink from "~icons/lucide/external-link";
import LucideMinus from "~icons/lucide/minus";
import LucidePlus from "~icons/lucide/plus";
import LucideX from "~icons/lucide/x";
import { __ } from "../translation";
import type { useImageLightbox } from "./useImageLightbox";

const props = defineProps<{ lightbox: ReturnType<typeof useImageLightbox> }>();
const { images, index, current, move, close, restoreFocus } = props.lightbox;
const dialog = ref<HTMLDialogElement>();
const closeButton = ref<HTMLButtonElement>();
const stage = ref<HTMLElement>();
const image = ref<HTMLImageElement>();
const state = ref<"loading" | "ready" | "error">("loading");
const webUrl = computed(() =>
  /^https?:/i.test(current.value?.src || "") ? current.value?.src : ""
);

const MIN_SCALE = 1;
const MAX_SCALE = 6;
const DRAG_THRESHOLD = 5;
const scale = ref(MIN_SCALE);
const x = ref(0);
const y = ref(0);

let pointer: {
  id: number;
  downX: number;
  downY: number;
  originX: number;
  originY: number;
  pan: boolean;
  backdrop: boolean;
  moved: boolean;
} | null = null;

function resetTransform() {
  scale.value = MIN_SCALE;
  x.value = 0;
  y.value = 0;
}

watch(current, (item) => {
  state.value = item?.src ? "loading" : "error";
  pointer = null;
  resetTransform();
});

let unlockScroll: (() => void) | undefined;
watch(
  () => Boolean(current.value),
  (visible) => {
    if (visible) {
      dialog.value!.showModal();
      closeButton.value!.focus();
      const overflow = document.body.style.overflow;
      document.body.style.overflow = "hidden";
      unlockScroll = () => {
        document.body.style.overflow = overflow;
      };
    } else {
      dialog.value?.close();
      unlockScroll?.();
      unlockScroll = undefined;
      restoreFocus();
    }
  },
  { flush: "post" }
);

onBeforeUnmount(() => unlockScroll?.());

function onKeydown(event: KeyboardEvent) {
  if (event.key === "Escape") {
    event.preventDefault();
    close();
  } else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
    event.preventDefault();
    move(event.key === "ArrowLeft" ? -1 : 1);
  } else if (event.key === "Tab") {
    const controls = dialog.value!.querySelectorAll<HTMLElement>(
      "button:not([disabled]), a[href]"
    );
    const first = controls[0];
    const last = controls[controls.length - 1];
    const edge = event.shiftKey ? first : last;
    if (
      document.activeElement === edge ||
      !dialog.value!.contains(document.activeElement)
    ) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    }
  }
}

function clampPan(nextX: number, nextY: number) {
  if (!stage.value || !image.value) return;
  const maxX = Math.max(
    0,
    (image.value.offsetWidth * scale.value - stage.value.clientWidth) / 2
  );
  const maxY = Math.max(
    0,
    (image.value.offsetHeight * scale.value - stage.value.clientHeight) / 2
  );
  x.value = Math.min(maxX, Math.max(-maxX, nextX));
  y.value = Math.min(maxY, Math.max(-maxY, nextY));
}

function zoom(next: number, anchorX = 0, anchorY = 0) {
  if (state.value !== "ready") return;
  const limit = Math.min(MAX_SCALE, Math.max(MIN_SCALE, next));
  if (limit === MIN_SCALE) {
    resetTransform();
    return;
  }
  const ratio = limit / scale.value;
  scale.value = limit;
  clampPan(
    anchorX + (x.value - anchorX) * ratio,
    anchorY + (y.value - anchorY) * ratio
  );
}

function zoomAtPointer(next: number, event: MouseEvent) {
  const rect = stage.value!.getBoundingClientRect();
  zoom(
    next,
    event.clientX - rect.left - rect.width / 2,
    event.clientY - rect.top - rect.height / 2
  );
}

function wheelZoom(event: WheelEvent) {
  const delta =
    event.deltaY *
    (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 100 : 1);
  zoomAtPointer(scale.value * Math.exp(-delta * 0.002), event);
}

function toggleZoom(event: MouseEvent) {
  window.getSelection()?.removeAllRanges();
  zoomAtPointer(scale.value === MIN_SCALE ? 2 : MIN_SCALE, event);
}

function startPointer(event: PointerEvent) {
  if (!event.isPrimary || event.button !== 0) return;
  pointer = {
    id: event.pointerId,
    downX: event.clientX,
    downY: event.clientY,
    originX: x.value,
    originY: y.value,
    pan: event.target === image.value && scale.value > MIN_SCALE,
    backdrop: event.target === stage.value,
    moved: false,
  };
}

function movePointer(event: PointerEvent) {
  if (!pointer || pointer.id !== event.pointerId) return;
  const dx = event.clientX - pointer.downX;
  const dy = event.clientY - pointer.downY;
  if (!pointer.moved && Math.hypot(dx, dy) > DRAG_THRESHOLD) {
    pointer.moved = true;
    if (pointer.pan) stage.value!.setPointerCapture(event.pointerId);
  }
  if (pointer.pan && pointer.moved)
    clampPan(pointer.originX + dx, pointer.originY + dy);
}

function endPointer(event: PointerEvent) {
  if (!pointer || pointer.id !== event.pointerId) return;
  const { backdrop, moved, downX, downY } = pointer;
  pointer = null;
  if (
    backdrop &&
    !moved &&
    event.target === stage.value &&
    Math.hypot(event.clientX - downX, event.clientY - downY) <= DRAG_THRESHOLD
  )
    close();
}

watchEffect((onCleanup) => {
  if (!stage.value) return;
  const observer = new ResizeObserver(() => clampPan(x.value, y.value));
  observer.observe(stage.value);
  onCleanup(() => observer.disconnect());
});
</script>

<style scoped>
.image-lightbox {
  color-scheme: dark;
  background-color: Canvas;
  color: CanvasText;
}
.control {
  display: inline-flex;
  min-width: 2rem;
  min-height: 2rem;
  align-items: center;
  justify-content: center;
  border-radius: 0.375rem;
}
.control:hover,
.control:focus-visible {
  background: color-mix(in srgb, CanvasText 15%, transparent);
}
.control:disabled {
  opacity: 0.5;
}
</style>
