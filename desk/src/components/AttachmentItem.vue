<template>
  <span>
    <a :href="preview || isImage ? undefined : url" target="_blank">
      <Button
        :label="label"
        theme="gray"
        variant="outline"
        @click="openPreview($event)"
      >
        <template #prefix>
          <LucidePaperclip class="h-4 w-4" />
        </template>
        <template #suffix>
          <slot name="suffix" />
        </template>
      </Button>
    </a>
    <Dialog v-if="preview" v-model:open="showDialog" :title="label" size="4xl">
      <template #default>
        <div
          v-if="preview === 'text'"
          class="prose prose-sm max-w-none whitespace-pre-wrap"
        >
          {{ content }}
        </div>
        <video
          v-if="preview === 'video'"
          :src="url"
          controls
          class="m-auto max-h-[70vh] rounded-4 border"
        />
      </template>
    </Dialog>
  </span>
</template>

<script setup lang="ts">
import { isImageAttachment } from "@helpdesk/shared/image-lightbox";
import { Button, Dialog } from "frappe-ui";
import { getType as getMime } from "mime";
import { ref } from "vue";
import LucidePaperclip from "~icons/lucide/paperclip";

interface P {
  label: string;
  url?: string | null;
}

const props = withDefaults(defineProps<P>(), {
  url: null,
});

// browsers render only some image/video mimes (.dwg is image/vnd.dwg, .avi is
// video/x-msvideo) — anything absent here becomes a download link like pdf
type Preview = "video" | "text";

const PREVIEWS: Record<string, Preview> = {
  "video/mp4": "video",
  "video/webm": "video",
  "video/ogg": "video",
  "video/x-m4v": "video",
  "text/plain": "text",
};

const emit = defineEmits<{ "preview-image": [event: MouseEvent] }>();
const isImage = isImageAttachment({ file_name: props.label, file_url: props.url });
const showDialog = ref(false);
const mimeType = getMime(props.label) || "";
const preview = props.url ? PREVIEWS[mimeType] : undefined;
const content = ref("");

function openPreview(event: MouseEvent) {
  if (isImage) {
    emit("preview-image", event);
    return;
  }
  if (!preview) return;
  if (preview === "text") {
    fetch(props.url).then((res) => res.text().then((t) => (content.value = t)));
  }
  showDialog.value = !showDialog.value;
}
</script>
