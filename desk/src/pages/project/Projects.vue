<template>
  <div class="flex flex-col">
    <LayoutHeader>
      <template #left-header>
        <h1 class="text-lg-medium text-ink-gray-9">{{ __("Projects") }}</h1>
      </template>
      <template #right-header>
        <Button
          v-if="canManage"
          :label="__('Create')"
          variant="solid"
          @click="openProject()"
        >
          <template #prefix><LucidePlus class="size-4" /></template>
        </Button>
      </template>
    </LayoutHeader>
    <ListViewBuilder ref="listView" :options="options" />
    <ProjectDialog
      v-if="showDialog"
      v-model="showDialog"
      :name="projectName"
      :editable="canManage"
      @saved="listView.reload()"
    />
  </div>
</template>

<script setup lang="ts">
import LayoutHeader from "@/components/LayoutHeader.vue";
import ListViewBuilder from "@/components/ListViewBuilder.vue";
import { useAuthStore } from "@/stores/auth";
import { __ } from "@/translation";
import { Button, usePageMeta } from "frappe-ui";
import { computed, h, ref } from "vue";
import ProjectDialog from "./ProjectDialog.vue";

const auth = useAuthStore();
const canManage = computed(() => auth.isManager || auth.isAdmin);
const listView = ref();
const showDialog = ref(false);
const projectName = ref("");
function openProject(row?: { name: string }) {
  projectName.value = row?.name || "";
  showDialog.value = true;
}

const checkColumn = {
  custom: ({ item }) => h("span", item ? __("Yes") : __("No")),
};
const options = {
  doctype: "HD Project",
  selectable: false,
  onRowClick: openProject,
  columnConfig: { enabled: checkColumn, is_default: checkColumn },
  emptyState: { title: __("No projects found") },
};
usePageMeta(() => ({ title: __("Projects") }));
</script>
