use super::*;

service!(Finance, finance);
filter!(Transaction, FinanceFilter);
filter!(Payout, FinanceFilter);
filter!(Card, UserFilter);

fn payment_input(payment: Payment) -> Result<Value> {
    let Payment {
        value,
        provider_id,
        mut fields,
    } = payment;
    if value <= Decimal::ZERO {
        return Err(Error::Invalid("amount must be positive"));
    }
    if fields.contains_key("value") || fields.contains_key("providerId") {
        return Err(Error::Invalid(
            "provider fields conflict with amount or providerId",
        ));
    }
    id(&provider_id)?;
    let number = value
        .to_string()
        .parse::<serde_json::Number>()
        .map_err(|_| Error::Invalid("amount"))?;
    fields.insert("value".into(), Value::Number(number));
    fields.insert("providerId".into(), Value::String(provider_id));
    Ok(Value::Object(fields))
}

impl<'a> Finance<'a> {
    /// Sale credits for the authenticated seller, without payout details.
    pub fn seller_credits(&self) -> List<'a, SellerCredit> {
        let mut list = List::new(
            self.0,
            "sellerCredits",
            json!({"operation":"SELL","direction":"IN"}),
        );
        list.mine = true;
        list
    }

    pub fn transactions(&self) -> List<'a, Transaction> {
        List::new(self.0, "transactions", json!({}))
    }
    pub fn payouts(&self) -> List<'a, Payout> {
        List::new(self.0, "payouts", json!({}))
    }
    pub fn cards(&self) -> List<'a, Card> {
        List::new(self.0, "verifiedCards", json!({}))
    }

    pub async fn transaction(&self, transaction_id: &str) -> Result<Option<Transaction>> {
        self.0
            .request("transaction", json!({"id":id(transaction_id)?}), None)
            .await
    }
    /// Submit one withdrawal. Never retry an uncertain result without reconciliation.
    pub async fn withdraw(&self, payment: Payment) -> Result<Transaction> {
        let input = payment_input(payment)?;
        self.0
            .request("requestWithdrawal", json!({"input":input}), None)
            .await
    }
    /// Provider-specific payout data is forwarded as a GraphQL input object.
    pub async fn create_payout(&self, input: ProviderInput) -> Result<Payout> {
        self.0
            .request("createPayout", json!({"input":input}), None)
            .await
    }
    /// Returns the HTTPS URL without opening or fetching it.
    pub async fn payment_url(&self, payment: Payment) -> Result<String> {
        let input = payment_input(payment)?;
        let url: String = self
            .0
            .request("createPaymentURL", json!({"input":input}), None)
            .await?;
        if !url.starts_with("https://")
            || url.chars().any(char::is_whitespace)
            || !reqwest::Url::parse(&url).is_ok_and(|parsed| {
                parsed.has_host() && parsed.username().is_empty() && parsed.password().is_none()
            })
        {
            return Err(Error::UnknownMutationResult("createPaymentURL"));
        }
        Ok(url)
    }
    pub async fn choose_card(&self, card_id: &str) -> Result<bool> {
        self.0
            .request("setChosenCard", json!({"input":{"id":id(card_id)?}}), None)
            .await
    }
}
