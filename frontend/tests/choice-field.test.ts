// @vitest-environment jsdom
import { mount } from "@vue/test-utils";
import { expect, it } from "vitest";
import ChoiceField from "../src/components/ChoiceField.vue";

const options = Array.from({ length: 6 }, (_, index) => ({
  value: String(index + 1),
  label: `选项 ${index + 1}`,
}));

it("preserves the selected value and change events when the option count crosses the dropdown threshold", async () => {
  const field = mount(ChoiceField, {
    props: {
      label: "题库",
      modelValue: "2",
      options: options.slice(0, 3),
      "onUpdate:modelValue": (value) => field.setProps({ modelValue: value }),
    },
  });
  expect(field.find("select").exists()).toBe(false);
  expect(field.get<HTMLInputElement>('input[value="2"]').element.checked).toBe(
    true,
  );
  await field.get('input[value="3"]').setValue(true);
  expect(field.emitted("change")).toEqual([["3"]]);

  // Four or more options become a dropdown, keeping the chosen value.
  await field.setProps({ options: options.slice(0, 4) });
  expect(field.find("fieldset").exists()).toBe(false);
  expect(field.get("select").element.value).toBe("3");
  await field.get("select").setValue("4");
  expect(field.emitted("change")).toEqual([["3"], ["4"]]);

  await field.setProps({ options: options.slice(0, 5) });
  expect(field.get("select").element.value).toBe("4");

  await field.setProps({ options: options.slice(0, 3) });
  expect(field.find("select").exists()).toBe(false);
  expect(field.find("fieldset").exists()).toBe(true);
  field.unmount();
});

it("uses selection boxes for form fields and keeps capsules for compact filters", () => {
  const field = mount(ChoiceField, {
    props: {
      label: "面试难度",
      modelValue: "2",
      options: options.slice(0, 3),
    },
  });
  expect(field.get(".choice-options").classes()).toContain("is-field");
  expect(field.get(".choice-options").classes()).not.toContain("is-segmented");
  expect(field.findAll(".choice-pill")).toHaveLength(3);
  expect(field.get<HTMLInputElement>('input[value="2"]').element.checked).toBe(
    true,
  );
  field.unmount();

  const filter = mount(ChoiceField, {
    props: {
      label: "检索策略",
      modelValue: "1",
      options: options.slice(0, 3),
      hideLabel: true,
    },
  });
  expect(filter.get(".choice-options").classes()).toContain("is-segmented");
  filter.unmount();

  const forced = mount(ChoiceField, {
    props: {
      label: "岗位来源",
      modelValue: "1",
      options: options.slice(0, 3),
      variant: "segmented",
    },
  });
  expect(forced.get(".choice-options").classes()).toContain("is-segmented");
  forced.unmount();

  // Entity pickers request a dropdown explicitly, even with few options.
  const dropdown = mount(ChoiceField, {
    props: {
      label: "选择简历",
      modelValue: "1",
      options: options.slice(0, 2),
      variant: "select",
    },
  });
  expect(dropdown.find("select").exists()).toBe(true);
  expect(dropdown.get("select").element.value).toBe("1");
  dropdown.unmount();
});

it("hides the dropdown prompt from the list but keeps required validation", () => {
  const field = mount(ChoiceField, {
    props: {
      label: "简历",
      modelValue: "",
      options: options.slice(0, 3),
      placeholder: "选择已解析简历",
      required: true,
      variant: "select",
    },
  });
  const prompt = field.get("option[value='']");
  expect(prompt.text()).toContain("选择已解析简历");
  expect(prompt.attributes("hidden")).toBeDefined();
  expect(prompt.attributes("disabled")).toBeDefined();
  expect(field.get("select").element.validity.valueMissing).toBe(true);
  expect(field.findAll("option")).toHaveLength(4);
  field.unmount();
});

it("shows an empty message and retains native required and disabled semantics", async () => {
  const field = mount(ChoiceField, {
    props: {
      label: "简历",
      modelValue: "",
      options: [],
      placeholder: "选择已解析简历",
      required: true,
    },
  });
  expect(field.text()).toContain("选择已解析简历");
  expect(field.find("input, select").exists()).toBe(false);

  await field.setProps({ options: options.slice(0, 2) });
  const input = field.get<HTMLInputElement>('input[value="1"]');
  expect(input.element.validity.valueMissing).toBe(true);
  await field.setProps({ disabled: true });
  expect(field.get("fieldset").element.disabled).toBe(true);
  expect(input.element.willValidate).toBe(false);
  field.unmount();
});
