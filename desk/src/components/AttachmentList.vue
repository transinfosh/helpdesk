<template>
  <div v-if="attachments.length" class="flex flex-wrap gap-2">
    <AttachmentItem
      v-for="attachment in attachments"
      :key="attachment.file_url"
      :label="attachment.file_name"
      :url="attachment.file_url"
      @preview-image="lightbox.fromAttachment(attachments, attachment, $event)"
    >
      <template #suffix>
        <LucideX
          class="size-3.5 cursor-pointer text-ink-gray-6 transition-colors hover:text-ink-gray-9"
          @click.stop.prevent="emit('remove', attachment)"
        />
      </template>
    </AttachmentItem>
    <ImageLightbox :lightbox="lightbox" />
  </div>
</template>

<script setup lang="ts">
import { AttachmentItem } from "@/components";
import { ImageLightbox, useImageLightbox } from "@helpdesk/shared/image-lightbox";
import LucideX from "~icons/lucide/x";

interface Attachment {
  file_url: string;
  file_name: string;
}

withDefaults(defineProps<{ attachments?: Attachment[] }>(), {
  attachments: () => [],
});

const lightbox = useImageLightbox();
const emit = defineEmits<{ remove: [attachment: Attachment] }>();
</script>
