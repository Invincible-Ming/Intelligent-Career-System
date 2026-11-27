<script setup lang="ts">
import { computed, useId } from "vue";

const props = defineProps<{
  label: string;
  options: readonly { value: string; label: string }[];
  placeholder?: string;
  required?: boolean;
  disabled?: boolean;
  hideLabel?: boolean;
  /** segmented = capsule, field = selection boxes, select = dropdown. */
  variant?: "segmented" | "field" | "select";
}>();
const value = defineModel<string>({ required: true });
const emit = defineEmits<{ change: [value: string] }>();
const id = useId();

// One place decides the presentation:
//  - 4+ options or an explicit request become a dropdown;
//  - compact filters keep the segmented capsule;
//  - the rest become selection boxes with a check indicator.
const layout = computed<"segmented" | "field" | "select">(() => {
  if (props.variant) return props.variant;
  if (props.options.length >= 4) return "select";
  return props.hideLabel ? "segmented" : "field";
});

function choose(next: string) {
  if (props.disabled || next === value.value) return;
  value.value = next;
  emit("change", next);
}
</script>

<template>
  <div class="choice-field">
    <template v-if="layout === 'select'">
      <label :for="id" :class="{ 'choice-hidden': hideLabel }">{{
        label
      }}</label>
      <select
        :id="id"
        :value="value"
        :disabled="disabled"
        :required="required"
        @change="choose(($event.target as HTMLSelectElement).value)"
      >
        <!-- The prompt is the closed-state label, not a real choice. Keep it
             out of the open list while preserving required-field validation. -->
        <option v-if="placeholder" value="" hidden disabled>
          {{ placeholder }}
        </option>
        <option
          v-for="option in options"
          :key="option.value"
          :value="option.value"
        >
          {{ option.label }}
        </option>
      </select>
    </template>
    <fieldset v-else class="choice-group" :disabled="disabled">
      <legend :class="{ 'choice-hidden': hideLabel }">{{ label }}</legend>
      <div
        v-if="options.length"
        class="choice-options"
        :class="layout === 'segmented' ? 'is-segmented' : 'is-field'"
      >
        <label
          v-for="option in options"
          :key="option.value"
          class="choice-pill"
          data-spring-press
          :aria-disabled="disabled || undefined"
        >
          <input
            class="choice-hidden"
            type="radio"
            :name="id"
            :value="option.value"
            :checked="option.value === value"
            :required="required"
            @change="choose(option.value)"
          />
          <span>{{ option.label }}</span>
        </label>
      </div>
      <p v-else class="choice-empty">{{ placeholder || "暂无可选项" }}</p>
    </fieldset>
  </div>
</template>

<style scoped>
.choice-field,
.choice-group {
  min-width: 0;
}

.choice-field > label,
.choice-group > legend {
  padding: 0;
  margin: 0 0 var(--space-2);
  color: var(--text-secondary);
  font-size: 13.5px;
  font-weight: 550;
}

.choice-group {
  border: 0;
  margin: 0;
  padding: 0;
}

/* Compact filters and view switches: a segmented control is still a capsule. */
.choice-options.is-segmented {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}

/* Form choices: selection boxes that wrap to a single column on narrow wires. */
.choice-options.is-field {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: var(--space-2);
}

.choice-options .choice-pill {
  position: relative;
  display: inline-flex;
  align-items: center;
  max-width: 100%;
  min-height: var(--control-height);
  margin: 0;
  padding: 6px 14px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-secondary);
  cursor: pointer;
  line-height: 1.45;
  overflow-wrap: anywhere;
  scale: var(--button-scale, none);
  transition:
    background-color var(--duration-fast) var(--ease-out),
    border-color var(--duration-fast) var(--ease-out),
    color var(--duration-fast) var(--ease-out),
    box-shadow var(--duration-fast) var(--ease-out);
}

.choice-options.is-segmented .choice-pill {
  border-radius: var(--radius-pill);
  corner-shape: round;
}

/* A radio-style indicator makes the single-choice state unambiguous. */
.choice-options.is-field .choice-pill {
  justify-content: flex-start;
  gap: 10px;
  min-height: 48px;
  padding: 10px 14px;
  border-radius: var(--control-radius);
  corner-shape: var(--corner-shape);
}

.choice-options.is-field .choice-pill::after {
  content: "";
  width: 18px;
  height: 18px;
  margin-left: auto;
  flex: none;
  border: 1.5px solid var(--border-strong);
  border-radius: var(--radius-circle);
  corner-shape: round;
  background: var(--surface);
  transition:
    border-color var(--duration-fast) var(--ease-out),
    background-color var(--duration-fast) var(--ease-out),
    box-shadow var(--duration-fast) var(--ease-out);
}

.choice-options.is-field .choice-pill:has(:checked)::after {
  border-color: var(--accent);
  background: var(--accent);
  box-shadow: inset 0 0 0 4px var(--surface);
}

.choice-pill:hover:not([aria-disabled="true"]) {
  border-color: var(--border-strong);
  background: var(--subtle);
}

.choice-pill:has(:checked),
.choice-pill:has(:checked):hover {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
}

.choice-pill:has(:focus-visible) {
  outline: 3px solid var(--focus-ring);
  outline-offset: 2px;
}

.choice-pill[aria-disabled="true"] {
  opacity: 0.65;
  cursor: not-allowed;
}

.choice-hidden,
.choice-field > .choice-hidden,
.choice-group > .choice-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  min-height: 0;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
  border: 0;
}

.choice-empty {
  margin: 0;
  padding: 10px 0;
  color: var(--muted);
  font-size: 14px;
}
</style>
