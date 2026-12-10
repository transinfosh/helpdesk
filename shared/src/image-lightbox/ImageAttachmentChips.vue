<template>
  <template v-for="(file, index) in files" :key="`${file.file_url}:${index}`">
    <Button
      v-if="isImageAttachment(file)"
      variant="outline"
      :label="file.file_name"
      icon-left="lucide-paperclip"
      @click="lightbox.fromAttachment(files, file, $event)"
    />
    <AttachmentChip v-else :label="file.file_name" :url="file.file_url" />
  </template>
</template>

<script setup lang="ts">
import AttachmentChip from "@framework/ui/components/ActivityTimeline/AttachmentChip.vue";
import { Button } from "frappe-ui";
import { injectImageLightbox, isImageAttachment } from "./useImageLightbox";

type Attachment = { file_name: string; file_url: string };
defineProps<{ files: Attachment[] }>();
const lightbox = injectImageLightbox();
</script>
