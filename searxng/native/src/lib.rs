use pyo3::prelude::*;

fn scan(text: &str, start: usize, open_char: char, close_char: char) -> Option<usize> {
    let mut depth: isize = 0;
    let mut quote = None;
    let mut escaped = false;

    for (index, character) in text.chars().enumerate().skip(start) {
        if let Some(delimiter) = quote {
            if escaped {
                escaped = false;
            } else if character == '\\' {
                escaped = true;
            } else if character == delimiter {
                quote = None;
            }
        } else if matches!(character, '"' | '\'' | '`') {
            quote = Some(character);
        } else if character == open_char {
            depth += 1;
        } else if character == close_char {
            depth -= 1;
            if depth == 0 {
                return Some(index);
            }
        }
    }
    None
}

#[pyfunction]
fn find_matching_bracket(
    text: &str,
    start: usize,
    open_char: char,
    close_char: char,
) -> Option<usize> {
    scan(text, start, open_char, close_char)
}

#[pymodule]
fn searxng_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(find_matching_bracket, module)?)?;
    module.add_function(wrap_pyfunction!(compact_object_to_json, module)?)
}

fn copy_string(text: &str, position: &mut usize, output: &mut String) -> Option<()> {
    let bytes = text.as_bytes();
    let start = *position;
    *position += 1;
    while let Some(&byte) = bytes.get(*position) {
        match byte {
            b'"' => {
                *position += 1;
                output.push_str(&text[start..*position]);
                return Some(());
            }
            b'\\' => {
                *position += 1;
                match bytes.get(*position)? {
                    b'"' | b'b' | b'f' | b'n' | b'r' | b't' => {}
                    b'u' => {
                        let digits = bytes.get(*position + 1..*position + 5)?;
                        if !digits.iter().all(u8::is_ascii_hexdigit) {
                            return None;
                        }
                        *position += 4;
                    }
                    _ => return None,
                }
            }
            0..=31 => return None,
            _ => {}
        }
        *position += 1;
    }
    None
}

fn copy_number(text: &str, position: &mut usize, output: &mut String) -> Option<()> {
    let bytes = text.as_bytes();
    let start = *position;
    if bytes.get(*position) == Some(&b'-') {
        *position += 1;
    }
    match bytes.get(*position)? {
        b'0' => *position += 1,
        b'1'..=b'9' => {
            while bytes.get(*position).is_some_and(u8::is_ascii_digit) {
                *position += 1;
            }
        }
        _ => return None,
    }
    for marker in *b".e" {
        let next = bytes.get(*position).copied();
        if next != Some(marker) && !(marker == b'e' && next == Some(b'E')) {
            continue;
        }
        *position += 1;
        if marker == b'e' && matches!(bytes.get(*position), Some(b'+' | b'-')) {
            *position += 1;
        }
        let digits_start = *position;
        while bytes.get(*position).is_some_and(u8::is_ascii_digit) {
            *position += 1;
        }
        if *position == digits_start {
            return None;
        }
    }
    output.push_str(&text[start..*position]);
    Some(())
}

fn convert_value(
    text: &str,
    position: &mut usize,
    output: &mut String,
    depth: usize,
) -> Option<()> {
    if depth > 64 {
        return None;
    }
    let bytes = text.as_bytes();
    let first = *bytes.get(*position)?;
    if first == b'"' {
        return copy_string(text, position, output);
    }
    if first == b'-' || first.is_ascii_digit() {
        return copy_number(text, position, output);
    }
    if first != b'{' && first != b'[' {
        for (input, replacement) in [
            ("true", "true"),
            ("false", "false"),
            ("null", "null"),
            ("void 0", "null"),
            ("undefined", "null"),
        ] {
            if text[*position..].starts_with(input) {
                *position += input.len();
                output.push_str(replacement);
                return Some(());
            }
        }
        return None;
    }
    let closing = if first == b'{' { b'}' } else { b']' };
    output.push(char::from(first));
    *position += 1;
    if bytes.get(*position) != Some(&closing) {
        loop {
            if first == b'{' {
                if bytes.get(*position) == Some(&b'"') {
                    copy_string(text, position, output)?;
                } else {
                    let start = *position;
                    let key_start = *bytes.get(start)?;
                    if !key_start.is_ascii_alphabetic() && !matches!(key_start, b'_' | b'$') {
                        return None;
                    }
                    while bytes.get(*position).is_some_and(|byte| {
                        byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'$')
                    }) {
                        *position += 1;
                    }
                    let key = &text[start..*position];
                    if key.contains("undefined") {
                        return None;
                    }
                    output.push('"');
                    output.push_str(key);
                    output.push('"');
                }
                if bytes.get(*position) != Some(&b':') {
                    return None;
                }
                output.push(':');
                *position += 1;
            }
            convert_value(text, position, output, depth + 1)?;
            match bytes.get(*position)? {
                b',' => {
                    output.push(',');
                    *position += 1;
                }
                byte if *byte == closing => break,
                _ => return None,
            }
        }
    }
    output.push(char::from(closing));
    *position += 1;
    Some(())
}

#[pyfunction]
fn compact_object_to_json(text: &str) -> Option<String> {
    // ponytail: compact payloads <=8 MiB/64 levels; other syntax stays upstream until parity-tested.
    if text.len() > 8 * 1024 * 1024 {
        return None;
    }
    let text = text.trim_matches(|character: char| character.is_ascii_whitespace());
    let mut output = String::with_capacity(text.len());
    let mut position = 0;
    convert_value(text, &mut position, &mut output, 0)?;
    (position == text.len()).then_some(output)
}

#[cfg(test)]
mod tests {
    use super::{compact_object_to_json, scan};

    #[test]
    fn converts_compact_objects_and_declines_uncommon_syntax() {
        assert_eq!(
            compact_object_to_json(
                r#" {data:[{title:"a:b",value:void 0,items:[-1.5e+2,true,null]}]} "#
            ),
            Some(r#"{"data":[{"title":"a:b","value":null,"items":[-1.5e+2,true,null]}]}"#.into())
        );
        assert_eq!(
            compact_object_to_json(r#"{"q":"\"\u1234"}"#),
            Some(r#"{"q":"\"\u1234"}"#.into())
        );
        for text in [
            "",
            "{a: 1}",
            "{a:'b'}",
            "{a:1,}",
            "{a:.5}",
            "{a:1_000}",
            "{a:01}",
            "{a:1.}",
            "{a:1e}",
            "{a:1e+}",
            "{a:-}",
            "{undefinedKey:1}",
            "{a:undefinedX}",
            "[null]x",
            "{a:\"unterminated}",
            "{a:\"\u{1}\"}",
            r#"{a:"\\"}"#,
        ] {
            assert_eq!(compact_object_to_json(text), None, "{text:?}");
        }
        assert_eq!(
            compact_object_to_json(&("[".repeat(66) + "0" + &"]".repeat(66))),
            None
        );
        assert_eq!(
            compact_object_to_json(&" ".repeat(8 * 1024 * 1024 + 1)),
            None
        );
    }

    #[test]
    fn handles_quotes_nesting_and_python_character_indices() {
        assert_eq!(scan("prefix {\"}\": {}} tail", 7, '{', '}'), Some(15));
        assert_eq!(scan("\u{1f980} {\"\u{00e9}\":{}}", 2, '{', '}'), Some(9));
        assert_eq!(scan("[']', `]`, [1]]", 0, '[', ']'), Some(14));
        assert_eq!(scan("{\"\\\"}\":0}", 0, '{', '}'), Some(8));
        assert_eq!(scan("{\"unterminated}", 0, '{', '}'), None);
        assert_eq!(scan("{}", 2, '{', '}'), None);
        assert_eq!(scan("}}{}", 0, '{', '}'), None);
    }
}
