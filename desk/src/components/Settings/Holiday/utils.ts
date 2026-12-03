import { __ } from "@/translation";

export const getRepetitionText = (repetition: any) => {
  if (repetition.all) return __("Every week");

  return [
    repetition.first && __("Every first week"),
    repetition.second && __("Every second week"),
    repetition.third && __("Every third week"),
    repetition.fourth && __("Every fourth week"),
    repetition.fifth && __("Every fifth week"),
  ].filter(Boolean).join(", ");
};
