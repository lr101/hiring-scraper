export function selectCVLanguage(language = "auto", posting = "") {
  if (/^(en|english)$/i.test(language)) return "en";
  if (/^(de|german|deutsch)$/i.test(language)) return "de";
  if (
    /(?:apply|application|cv|resume|cover letter)[^.\n]{0,90}\bin (?:german|deutsch)\b|bewerbung[^.\n]{0,90}auf deutsch/i.test(
      posting,
    )
  )
    return "de";
  if (
    /(?:apply|application|cv|resume|cover letter)[^.\n]{0,90}\bin english\b|bewerbung[^.\n]{0,90}auf englisch/i.test(
      posting,
    )
  )
    return "en";
  const german =
    posting.match(
      /\b(wir|suchen|einen|eine|für|und|sie|ihre|aufgaben|kenntnisse|bewerbung|unser)\b/gi,
    ) || [];
  const english =
    posting.match(
      /\b(we|are|looking|for|and|you|your|the|experience|application|our)\b/gi,
    ) || [];
  return german.length > english.length ? "de" : "en";
}
