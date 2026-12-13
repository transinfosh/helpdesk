<template>
  <Dialog v-model:open="open" :title="title">
    <div v-if="load.loading && !load.data">{{ __("Loading...") }}</div>
    <div v-else-if="load.error && !load.data" role="alert">
      {{ getErrorMessage(load.error) }}
    </div>
    <div v-else class="flex flex-col gap-4">
      <FormControl
        v-model="form.title"
        :label="__('Project Name')"
        :disabled="!editable"
        required
      />
      <Link
        v-if="!name && !defaultCustomer"
        v-model="form.customer"
        :label="__('Customer')"
        doctype="HD Customer"
        required
      />
      <FormControl
        v-else
        :model-value="form.customer"
        :label="__('Customer')"
        disabled
      />
      <FormControl
        type="checkbox"
        :model-value="form.enabled"
        :label="__('Enabled')"
        :disabled="!editable"
        @update:model-value="setEnabled"
      />
      <FormControl
        v-model="form.is_default"
        type="checkbox"
        :label="__('Default')"
        :disabled="!editable || !form.enabled"
      />
      <section v-if="name && editable" class="flex flex-col gap-2 border-t pt-4">
        <h3 class="text-base font-medium">{{ __("Intake Token") }}</h3>
        <div class="text-sm text-ink-gray-7">
          <template v-if="load.data?.intake_token_prefix">
            <code>{{ load.data.intake_token_prefix }}…</code>
            <span class="ml-2">{{ dateFormat(load.data.intake_token_created_on) }}</span>
          </template>
          <template v-else>{{ __("Not generated") }}</template>
        </div>
        <div class="flex flex-wrap gap-2">
          <Button
            :label="load.data?.intake_token_prefix ? __('Regenerate') : __('Generate Token')"
            :loading="generate.loading"
            :disabled="!load.data?.enabled || !form.enabled || tokenActionLoading || load.loading || save.loading"
            @click="generateToken"
          />
          <Button
            v-if="load.data?.intake_token_prefix"
            :label="__('Revoke')"
            :loading="revoke.loading"
            :disabled="tokenActionLoading || load.loading || save.loading"
            @click="revokeToken"
          />
        </div>
        <div v-if="plaintextToken" class="flex flex-col gap-2">
          <div class="text-sm text-ink-gray-7">
            {{ __("Copy this token before closing the dialog. It will only be shown once.") }}
          </div>
          <div class="flex items-center gap-2">
            <FormControl
              class="min-w-0 flex-1"
              :model-value="plaintextToken"
              :aria-label="__('Intake Token')"
              readonly
            />
            <Button :label="__('Copy')" @click="copyToken" />
          </div>
        </div>
        <div v-if="generate.error || revoke.error" role="alert" class="text-sm">
          {{ getErrorMessage(generate.error || revoke.error) }}
        </div>
        <div v-if="load.error" role="alert" class="text-sm">
          {{ getErrorMessage(load.error) }}
        </div>
      </section>
      <div v-if="save.error" role="alert" class="text-sm text-ink-red-3">
        {{ getErrorMessage(save.error) }}
      </div>
    </div>
    <template #actions>
      <Button
        v-if="editable && !load.error"
        variant="solid"
        :label="name ? __('Save') : __('Create')"
        :loading="save.loading"
        :disabled="load.loading || tokenActionLoading || !form.title.trim() || !form.customer"
        @click="submit"
      />
    </template>
  </Dialog>
</template>

<script setup lang="ts">
import Link from "@/components/frappe-ui/Link.vue";
import { __ } from "@/translation";
import { dateFormat, getErrorMessage } from "@/utils";
import { Button, Dialog, FormControl, createResource, dialog, toast } from "frappe-ui";
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";

const props = defineProps<{
  name: string;
  editable: boolean;
  defaultCustomer?: string;
}>();
const emit = defineEmits<{ saved: [] }>();
const open = defineModel<boolean>();
const title = computed(() => {
  if (!props.name) return __("New Project");
  return props.editable ? __("Edit Project") : __("Project");
});
const doctype = "HD Project";
const form = reactive({
  title: "",
  customer: props.defaultCustomer || "",
  enabled: true,
  is_default: false,
});
let formInitialized = false;
const load = createResource({
  url: "frappe.client.get",
  params: { doctype, name: props.name },
  auto: !!props.name,
  onSuccess(doc) {
    if (formInitialized) return;
    formInitialized = true;
    Object.assign(form, {
      title: doc.title,
      customer: doc.customer,
      enabled: !!doc.enabled,
      is_default: !!doc.is_default,
    });
  },
});
const save = createResource({
  url: props.name ? "frappe.client.save" : "frappe.client.insert",
  onSuccess() {
    emit("saved");
    open.value = false;
  },
});
const plaintextToken = ref("");
const generate = createResource({
  url: "helpdesk.api.remote_intake.generate_project_intake_token",
  transform(result) {
    if (open.value) plaintextToken.value = result.token;
    return {};
  },
  onSuccess() {
    generate.promise = null;
    if (open.value) load.reload();
  },
});
const revoke = createResource({
  url: "helpdesk.api.remote_intake.revoke_project_intake_token",
  onSuccess() {
    plaintextToken.value = "";
    if (open.value) load.reload();
  },
});
const tokenActionLoading = computed(() => generate.loading || revoke.loading);
watch(open, (visible) => {
  if (!visible) clearToken();
}, { flush: "sync" });
onBeforeUnmount(clearToken);

function clearToken() {
  plaintextToken.value = "";
  generate.abort();
  generate.promise = null;
}

function generateToken() {
  const onConfirm = () => generate.submit({ project_name: props.name });
  if (!load.data?.intake_token_prefix) {
    onConfirm();
    return;
  }
  dialog.confirm({
    title: __("Regenerate intake token?"),
    message: __("The current token and outstanding portal links will stop working immediately."),
    confirmLabel: __("Regenerate"),
    onConfirm,
  });
}

function revokeToken() {
  dialog.confirm({
    title: __("Revoke intake token?"),
    message: __("The current token and outstanding portal links will stop working immediately."),
    confirmLabel: __("Revoke"),
    onConfirm: () => revoke.submit({ project_name: props.name }),
  });
}

async function copyToken() {
  try {
    await navigator.clipboard.writeText(plaintextToken.value);
    toast.success(__("Token copied"));
  } catch {
    toast.error(__("Couldn't copy. Select the text and copy it yourself."));
  }
}

function setEnabled(enabled: boolean) {
  form.enabled = enabled;
  if (!enabled) form.is_default = false;
}
function submit() {
  save.submit({
    doc: {
      doctype,
      ...(props.name
        ? {
            name: props.name,
            creation: load.data.creation,
            owner: load.data.owner,
            modified: load.data.modified,
          }
        : {}),
      ...form,
      enabled: Number(form.enabled),
      is_default: Number(form.is_default),
    },
  });
}
</script>
