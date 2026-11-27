<script setup lang="ts">
import { ref, watch } from "vue";
const props = defineProps<{
  modelValue: {
    goal: string;
    constraints: string[];
    success_criteria: string[];
  };
  disabled?: boolean;
}>();
const emit = defineEmits(["update:modelValue"]);
const constraints = ref(props.modelValue.constraints.join("\n"));
const criteria = ref(props.modelValue.success_criteria.join("\n"));
watch(
  () => props.modelValue.constraints,
  (values) => {
    if (JSON.stringify(values) !== JSON.stringify(lines(constraints.value)))
      constraints.value = values.join("\n");
  },
  { deep: true },
);
watch(
  () => props.modelValue.success_criteria,
  (values) => {
    if (JSON.stringify(values) !== JSON.stringify(lines(criteria.value)))
      criteria.value = values.join("\n");
  },
  { deep: true },
);
const lines = (value: string) =>
  value
    .split("\n")
    .map((s) => s.trim())
    .filter(Boolean)
    .slice(0, 12);
function update(key: string, value: unknown) {
  emit("update:modelValue", { ...props.modelValue, [key]: value });
}
</script>
<template>
  <fieldset :disabled="disabled" class="task-brief-fields">
    <label
      >本次目标<textarea
        :value="modelValue.goal"
        @input="update('goal', ($event.target as HTMLTextAreaElement).value)"
        rows="2"
        maxlength="500"
        required
        placeholder="例如：两周内准备杭州的 Agent 开发实习面试"
      />
    </label>
    <div class="two-col">
      <label
        >约束条件<textarea
          v-model="constraints"
          @input="
            update(
              'constraints',
              lines(($event.target as HTMLTextAreaElement).value),
            )
          "
          rows="3"
          maxlength="3000"
          placeholder="每行一条，例如：只使用我提供的经历，不补写项目数据"
        />
      </label>
      <label
        >完成标准<textarea
          v-model="criteria"
          @input="
            update(
              'success_criteria',
              lines(($event.target as HTMLTextAreaElement).value),
            )
          "
          rows="3"
          maxlength="3000"
          placeholder="每行一条，例如：题目覆盖项目取舍、异常处理和效果评测"
        />
      </label>
    </div>
    <small class="muted"
      >每类最多 12 条，每条最多 250
      字。目标约束不会自动开启联网或扩大工具权限。</small
    >
  </fieldset>
</template>
<style scoped>
.task-brief-fields {
  border: 0;
  padding: 0;
  margin: 0;
  min-width: 0;
  display: grid;
  gap: 16px;
}
</style>
