<template>
  <div v-if="typingUsers.length > 0" class="ps-2">
    <div class="flex items-center gap-2 text-sm text-ink-gray-5">
      <div class="flex items-center gap-1.5">
        <component :is="typingMessage" />
        <div class="typing-dots">
          <span></span>
          <span></span>
          <span></span>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { useTyping } from "@/composables/realtime";
import { useUserStore } from "@/stores/user";
import { __ } from "@/translation";
import { computed, h, onBeforeUnmount } from "vue";
import UserAvatar from "./UserAvatar.vue";

const props = defineProps({
  ticketId: {
    type: String,
    required: true,
  },
});

const { typingUsers, cleanup } = useTyping(props.ticketId);

const typingMessage = computed(() => {
  const count = typingUsers.length;
  if (count === 0) return null;
  const { getUser } = useUserStore();
  const firstUser = getUser(typingUsers[0])?.full_name || typingUsers[0];

  if (count === 1) {
    return h("div", { class: "flex items-center gap-1" }, [
      h(UserAvatar, { name: typingUsers[0], size: "sm" }),
      h("span", { class: "text-ink-gray-5" }, __("{0} is typing", firstUser)),
    ]);
  }
  if (count === 2) {
    const secondUser = getUser(typingUsers[1])?.full_name || typingUsers[1];
    return h("span", __("{0} and {1} are typing", firstUser, secondUser));
  }
  return h("span", __("{0} and {1} others are typing", firstUser, count - 1));
});

onBeforeUnmount(() => {
  cleanup();
});
</script>

<style scoped>
.typing-dots {
  display: inline-flex;
  gap: 2px;
  align-items: center;
}

.typing-dots span {
  height: 4px;
  width: 4px;
  background-color: #6b7280;
  border-radius: 50%;
  animation: typing 1.4s infinite ease-in-out;
}

.typing-dots span:nth-child(1) {
  animation-delay: -0.32s;
}

.typing-dots span:nth-child(2) {
  animation-delay: -0.16s;
}

@keyframes typing {
  0%,
  80%,
  100% {
    transform: scale(0);
    opacity: 0.5;
  }
  40% {
    transform: scale(1);
    opacity: 1;
  }
}
</style>
