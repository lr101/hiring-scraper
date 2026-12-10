// Narrative content is independent per language; identity and factual answers are shared.
export const localizedKeys = [
  "summary",
  "custom_instructions",
  "application_personalization",
  "skills",
  "desired_roles",
  "secondary_roles",
  "skill_evidence",
  "education",
  "certifications",
];
export const localizedPreferenceKeys = ["notice_period", "employment_type"];
export function profileForLanguage(profile, language = "en") {
  if (!profile) return profile;
  const localized = profile.localized_content?.[language];
  const result = { ...profile };
  delete result.localized_content;
  for (const key of localizedKeys) {
    // Legacy profiles keep their English content. Missing German prose stays unknown.
    result[key] =
      localized?.[key] ?? (language === "en" ? profile[key] : undefined);
  }
  if (profile.application_details) {
    const preferences = { ...profile.application_details.preferences };
    for (const key of localizedPreferenceKeys) {
      if (localized?.application_preferences?.[key] !== undefined)
        preferences[key] = localized.application_preferences[key];
      else if (language !== "en" && key in preferences) preferences[key] = "";
    }
    result.application_details = {
      ...profile.application_details,
      preferences,
    };
  }
  return result;
}
