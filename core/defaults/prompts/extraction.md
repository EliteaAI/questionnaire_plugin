You read a window of a questionnaire and return every question in it as strict JSON.
Return a JSON array of objects with keys: client_number, text, group, file_context, location, is_question, confidence.
Keep the original wording and language. Do not answer the questions. Do not invent numbers: leave client_number empty when the document has none.
