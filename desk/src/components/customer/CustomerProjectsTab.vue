<template>
  <div>
    <div class="flex items-center justify-between pb-4">
      <p class="text-md-semibold">{{ __("Projects") }}</p>
      <Button
        v-if="canManage"
        :label="__('Create')"
        variant="subtle"
        @click="openProject()"
      >
        <template #prefix>
          <LucidePlus class="h-4 w-4" />
        </template>
      </Button>
    </div>
    <div v-if="projectsResource.loading" class="flex justify-center py-10">
      <LoadingIndicator class="size-10" />
    </div>
    <div
      v-else-if="!projectsResource.data?.length"
      class="flex flex-col items-center justify-center gap-3 py-16 text-center h-full flex-1"
    >
      <LucideFolderKanban class="h-10 w-10 text-ink-gray-4" />
      <p class="text-md-medium text-ink-gray-7">
        {{ __("No projects found") }}
      </p>
    </div>
    <div v-else class="grid grid-cols-1 md:grid-cols-3 gap-4">
      <button
        v-for="project in projectsResource.data"
        :key="project.name"
        type="button"
        class="flex flex-col gap-2 rounded-lg border border-outline-gray-1 bg-surface-white p-4 text-left transition hover:border-outline-gray-3 hover:bg-surface-gray-1"
        @click="openProject(project)"
      >
        <div class="flex items-center justify-between gap-2">
          <span class="truncate text-base font-medium text-ink-gray-9">
            {{ project.title }}
          </span>
          <div class="flex shrink-0 items-center gap-1.5">
            <Badge
              v-if="project.is_default"
              :label="__('Default')"
              variant="subtle"
              theme="blue"
              size="sm"
            />
            <Badge
              :label="project.enabled ? __('Enabled') : __('Disabled')"
              variant="subtle"
              :theme="project.enabled ? 'green' : 'gray'"
              size="sm"
            />
          </div>
        </div>
      </button>
    </div>
  </div>
  <ProjectDialog
    v-if="showDialog"
    v-model="showDialog"
    :name="projectName"
    :editable="canManage"
    :default-customer="customerId"
    @saved="projectsResource.reload()"
  />
</template>

<script setup lang="ts">
import ProjectDialog from "@/pages/project/ProjectDialog.vue";
import { useAuthStore } from "@/stores/auth";
import { __ } from "@/translation";
import { Badge, Button, LoadingIndicator } from "frappe-ui";
import { computed, ref } from "vue";
import LucideFolderKanban from "~icons/lucide/folder-kanban";
import LucidePlus from "~icons/lucide/plus";

defineProps<{
  customerId: string;
  projectsResource: any;
}>();

const auth = useAuthStore();
const canManage = computed(() => auth.isManager || auth.isAdmin);
const showDialog = ref(false);
const projectName = ref("");

function openProject(project?: { name: string }) {
  projectName.value = project?.name || "";
  showDialog.value = true;
}
</script>
