use serde::{Deserialize, Serialize};

pub const TIME_RANGES: [&str; 5] = ["", "day", "week", "month", "year"];

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SearchConfig {
    pub search: SearchSettings,
    pub category: Vec<Category>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SearchSettings {
    pub language: String,
    pub languages: Vec<String>,
    pub safe_search: u8,
    #[serde(default)]
    pub time_range: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Category {
    pub id: String,
    pub label: String,
    #[serde(default)]
    pub kind: SearchKind,
    #[serde(default)]
    pub programmer_boost: bool,
    pub engines: Vec<String>,
}

#[derive(Debug, Clone, Copy, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum SearchKind {
    #[default]
    Text,
    Images,
}

#[derive(Debug, Clone, Copy, Serialize, PartialEq, Eq)]
pub struct SearchOptions {
    pub language: &'static str,
    pub safesearch: u8,
    pub time_range: &'static str,
}

impl Default for SearchOptions {
    fn default() -> Self {
        Self {
            language: "all",
            safesearch: 0,
            time_range: "",
        }
    }
}

impl SearchConfig {
    pub fn parse(value: &str) -> Result<Self, String> {
        let config: Self = toml::from_str(value).map_err(|_| "Invalid private-search TOML")?;
        let settings = &config.search;
        if settings.languages.is_empty()
            || settings.languages.len() > 32
            || settings
                .languages
                .iter()
                .enumerate()
                .any(|(index, language)| {
                    language.is_empty()
                        || language.len() > 35
                        || language == "auto"
                        || !language
                            .bytes()
                            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-')
                        || settings.languages[..index].contains(language)
                })
            || !settings.languages.contains(&settings.language)
            || settings.safe_search > 2
            || !TIME_RANGES.contains(&settings.time_range.as_str())
        {
            return Err("Invalid search defaults or language allowlist".into());
        }
        if config.category.is_empty() || config.category.len() > 16 {
            return Err("Configure 1..16 categories".into());
        }
        for (index, category) in config.category.iter().enumerate() {
            if category.id.is_empty()
                || category.id.len() > 32
                || !category.id.as_bytes()[0].is_ascii_lowercase()
                || !category
                    .id
                    .bytes()
                    .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
                || category.label.trim().is_empty()
                || category.label.len() > 64
                || category.label.chars().any(char::is_control)
                || config.category[..index]
                    .iter()
                    .any(|other| other.id == category.id || other.label == category.label)
                || (category.kind == SearchKind::Images && category.programmer_boost)
                || category.engines.is_empty()
                || category.engines.len() > 16
                || category.engines.iter().enumerate().any(|(index, name)| {
                    name.trim().is_empty()
                        || name.len() > 128
                        || name.chars().any(char::is_control)
                        || category.engines[..index].contains(name)
                })
            {
                return Err(
                    "Invalid category: use unique IDs, labels and 1..16 engine names".into(),
                );
            }
        }
        if !config
            .category
            .iter()
            .any(|category| category.id == "general" && category.kind == SearchKind::Text)
        {
            return Err("A general text category is required".into());
        }
        Ok(config)
    }
}

impl SearchSettings {
    pub fn options(
        &'static self,
        language: Option<&str>,
        safesearch: Option<&str>,
        time_range: Option<&str>,
    ) -> Result<SearchOptions, &'static str> {
        let language = language.unwrap_or(&self.language);
        let language = self
            .languages
            .iter()
            .find(|allowed| allowed.as_str() == language)
            .ok_or("unsupported language")?;
        let safesearch = match safesearch {
            None => self.safe_search,
            Some("0") => 0,
            Some("1") => 1,
            Some("2") => 2,
            _ => return Err("safesearch must be 0, 1 or 2"),
        };
        let time_range = time_range.unwrap_or(&self.time_range);
        let time_range = TIME_RANGES
            .iter()
            .copied()
            .find(|allowed| *allowed == time_range)
            .ok_or("time_range must be empty, day, week, month or year")?;
        Ok(SearchOptions {
            language,
            safesearch,
            time_range,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const DEFAULT: &str = include_str!("../../private-search.toml");

    #[test]
    fn default_categories_include_programming_and_new_genres() {
        let config = SearchConfig::parse(DEFAULT).unwrap();
        assert_eq!(
            config
                .category
                .iter()
                .map(|category| category.id.as_str())
                .collect::<Vec<_>>(),
            [
                "general",
                "tech",
                "programming",
                "images",
                "news",
                "science",
                "books"
            ]
        );
        assert!(
            config
                .category
                .iter()
                .find(|category| category.id == "programming")
                .unwrap()
                .programmer_boost
        );
    }

    #[test]
    fn rejects_invalid_config_without_silently_ignoring_typos() {
        for value in [
            DEFAULT.replace("safe_search = 1", "safe_search = 3"),
            DEFAULT.replace("safe_search = 1", "safe_serch = 1"),
            DEFAULT.replace("id = \"books\"", "id = \"general\""),
            DEFAULT.replace("id = \"books\"", "id = \"../books\""),
            DEFAULT.replace("id = \"general\"", "id = \"web\""),
            DEFAULT.replace("label = \"Books\"", "label = \"General\""),
            DEFAULT.replace("[\"openlibrary\"]", "[]"),
            DEFAULT.replace("[\"openlibrary\"]", "[\"openlibrary\", \"openlibrary\"]"),
            DEFAULT.replace("language = \"all\"", "language = \"auto\""),
            DEFAULT.replace("kind = \"images\"", "kind = \"videos\""),
            DEFAULT.replace("time_range = \"\"", "time_range = \"today\""),
        ] {
            assert!(SearchConfig::parse(&value).is_err(), "accepted {value}");
        }
    }

    #[test]
    fn request_options_are_canonical_and_bounded() {
        static SETTINGS: std::sync::LazyLock<SearchConfig> =
            std::sync::LazyLock::new(|| SearchConfig::parse(DEFAULT).unwrap());
        let settings = &SETTINGS.search;
        assert_eq!(
            settings.options(None, None, None).unwrap(),
            SearchOptions {
                language: "all",
                safesearch: 1,
                time_range: ""
            }
        );
        assert_eq!(
            settings
                .options(Some("en"), Some("2"), Some("week"))
                .unwrap(),
            SearchOptions {
                language: "en",
                safesearch: 2,
                time_range: "week"
            }
        );
        assert!(settings.options(Some("auto"), None, None).is_err());
        for value in ["-1", "3", "true", "01", ""] {
            assert!(settings.options(None, Some(value), None).is_err());
        }
        assert!(settings.options(None, None, Some("today")).is_err());
    }
}
