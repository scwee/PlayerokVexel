use super::*;

service!(Catalog, catalog);
service!(Items, items);
service!(Reviews, reviews);
service!(Workflows, workflows);

filter!(Game, GameFilter);
filter!(Item, ItemFilter);
filter!(Review, UserFilter);

impl<'a> Catalog<'a> {
    pub fn games(&self) -> List<'a, Game> {
        List::new(self.0, "games", json!({}))
    }
    pub async fn game(&self, game_id: &str) -> Result<Option<Game>> {
        self.0
            .request("GamePage", json!({"id":id(game_id)?}), None)
            .await
    }
    pub async fn game_by_slug(&self, slug: &str) -> Result<Option<Game>> {
        self.0
            .request("GamePage", json!({"slug":id(slug)?}), None)
            .await
    }
    pub async fn category(&self, category_id: &str) -> Result<Option<Category>> {
        self.0
            .request("GamePageCategory", json!({"id":id(category_id)?}), None)
            .await
    }
    pub async fn category_by_slug(&self, slug: &str) -> Result<Option<Category>> {
        self.0
            .request("GamePageCategory", json!({"slug":id(slug)?}), None)
            .await
    }
    pub fn obtaining_types(&self, category_id: &str) -> List<'a, ObtainingType> {
        List::new(
            self.0,
            "gameCategoryObtainingTypes",
            json!({"gameCategoryId":category_id}),
        )
    }
    pub fn data_fields(&self, category_id: &str) -> List<'a, DataField> {
        List::new(
            self.0,
            "gameCategoryDataFields",
            json!({"gameCategoryId":category_id}),
        )
    }
}
impl List<'_, DataField> {
    pub fn obtaining_type(mut self, type_id: &str) -> Self {
        self.filter["obtainingTypeId"] = json!(type_id);
        self
    }
}

fn rating(value: u8) -> Result<u8> {
    if !(1..=5).contains(&value) {
        return Err(Error::Invalid("rating must be 1..5"));
    }
    Ok(value)
}
impl<'a> Reviews<'a> {
    pub fn list(&self) -> List<'a, Review> {
        List::new(self.0, "testimonials", json!({}))
    }
    pub async fn create(&self, deal_id: &str, stars: u8, text: &str) -> Result<Review> {
        let input = json!({"dealId":id(deal_id)?,"rating":rating(stars)?,"text":text});
        self.0
            .request("createTestimonial", json!({"input":input}), None)
            .await
    }
    pub async fn update(&self, review_id: &str, changes: UpdateReview) -> Result<Review> {
        if let Field::Set(value) = changes.rating {
            rating(value)?;
        }
        let mut input = json!(changes);
        input["id"] = json!(id(review_id)?);
        self.0
            .request("updateTestimonial", json!({"input":input}), None)
            .await
    }
    pub async fn remove(&self, review_id: &str) -> Result<Receipt> {
        self.0
            .request("removeTestimonial", json!({"id":id(review_id)?}), None)
            .await
    }
}

fn money(price: Decimal) -> Result<Value> {
    if price < Decimal::ZERO {
        return Err(Error::Invalid("negative price"));
    }
    price
        .to_string()
        .parse::<serde_json::Number>()
        .map(Value::Number)
        .map_err(|_| Error::Invalid("price"))
}
fn validate_fields(fields: &[FieldValue]) -> Result<()> {
    for pair in fields {
        id(&pair.id)?;
    }
    Ok(())
}
impl UpdateItem {
    fn payload(&self) -> Result<Value> {
        if let Field::Set(name) = &self.name {
            id(name)?;
        }
        for values in [&self.attributes, &self.data_fields] {
            if let Field::Set(values) = values {
                validate_fields(values)?;
            }
        }
        let mut input = json!(self);
        if let Field::Set(price) = self.price {
            input["price"] = money(price)?;
        }
        Ok(input)
    }
}
impl PublishItem {
    fn validate(&self, require_priority: bool) -> Result<()> {
        id(&self.provider_id)?;
        match &self.priority_status_id {
            Some(value) => {
                id(value)?;
            }
            None if require_priority => return Err(Error::Invalid("priority_status_id required")),
            None => {}
        }
        Ok(())
    }
}
impl<'a> Items<'a> {
    pub fn list(&self) -> List<'a, Item> {
        List::new(self.0, "items", json!({}))
    }
    /// Always restrict to the authenticated user, even if a filter specifies a different owner.
    pub fn mine(&self) -> List<'a, Item> {
        let mut list = self.list();
        list.mine = true;
        list
    }
    pub async fn get(&self, item_id: &str) -> Result<Option<Item>> {
        self.0
            .request("item", json!({"id":id(item_id)?}), None)
            .await
    }
    pub async fn by_slug(&self, slug: &str) -> Result<Option<Item>> {
        self.0
            .request("item", json!({"slug":id(slug)?}), None)
            .await
    }
    pub async fn priorities(&self, item_id: &str, price: Decimal) -> Result<Vec<Priority>> {
        let vars = json!({"itemId":id(item_id)?,"price":money(price)?});
        self.0.request("itemPriorityStatuses", vars, None).await
    }
    pub async fn create(&self, item: CreateItem, attachments: Vec<Upload>) -> Result<Item> {
        id(&item.game_category_id)?;
        id(&item.name)?;
        if let Some(value) = &item.obtaining_type_id {
            id(value)?;
        }
        validate_fields(&item.data_fields)?;
        validate_fields(&item.attributes)?;
        money(item.price)?;
        if attachments.is_empty() {
            return Err(Error::Invalid("at least one item attachment required"));
        }
        // CreateItemInput uses a keyed attributes object and fieldId/value pairs.
        // Leave the shared FieldValue type unchanged for other operations.
        let mut input = json!(item);
        let mut attributes = serde_json::Map::new();
        for pair in item.attributes {
            if attributes
                .insert(pair.id, Value::String(pair.value))
                .is_some()
            {
                return Err(Error::Invalid("duplicate item attribute"));
            }
        }
        input["attributes"] = Value::Object(attributes);
        input["dataFields"] = Value::Array(
            item.data_fields
                .iter()
                .map(|p| json!({"fieldId":p.id,"value":p.value}))
                .collect(),
        );
        let vars = json!({"input":input,"attachments":vec![Value::Null;attachments.len()]});
        self.0.request_files("createItem", vars, attachments).await
    }
    pub async fn update(
        &self,
        item_id: &str,
        changes: &UpdateItem,
        attachments: Vec<Upload>,
    ) -> Result<Item> {
        let mut input = changes.payload()?;
        input["id"] = json!(id(item_id)?);
        let vars = json!({"input":input,"addedAttachments":vec![Value::Null;attachments.len()]});
        self.0.request_files("updateItem", vars, attachments).await
    }
    pub async fn remove(&self, item_id: &str) -> Result<Receipt> {
        self.0
            .request("removeItem", json!({"id":id(item_id)?}), None)
            .await
    }
    async fn publish_request(
        &self,
        op: &'static str,
        item_id: &str,
        options: &PublishItem,
    ) -> Result<Item> {
        options.validate(op == "increaseItemPriorityStatus")?;
        let mut input = json!(options);
        input["id"] = json!(id(item_id)?);
        self.0.request(op, json!({"input":input}), None).await
    }
    pub async fn publish(&self, item_id: &str, options: &PublishItem) -> Result<Item> {
        self.publish_request("publishItem", item_id, options).await
    }
    pub async fn raise_priority(&self, item_id: &str, options: &PublishItem) -> Result<Item> {
        self.publish_request("increaseItemPriorityStatus", item_id, options)
            .await
    }
    pub async fn remove_many(&self, ids: &[&str]) -> Result<BatchResult<Receipt>> {
        batch(ids, |key| self.remove(key)).await
    }
    pub async fn update_many(
        &self,
        ids: &[&str],
        changes: &UpdateItem,
    ) -> Result<BatchResult<Item>> {
        changes.payload()?;
        batch(ids, |key| self.update(key, changes, vec![])).await
    }
    pub async fn publish_many(
        &self,
        ids: &[&str],
        options: &PublishItem,
    ) -> Result<BatchResult<Item>> {
        options.validate(false)?;
        batch(ids, |key| self.publish(key, options)).await
    }
}

async fn batch<'a, T, F: Future<Output = Result<T>>>(
    ids: &[&'a str],
    call: impl Fn(&'a str) -> F,
) -> Result<BatchResult<T>> {
    let mut seen = HashSet::new();
    for &key in ids {
        if !seen.insert(id(key)?) {
            return Err(Error::Invalid("duplicate batch target"));
        }
    }
    let mut outcomes = Vec::with_capacity(ids.len());
    for &key in ids {
        outcomes.push(Outcome {
            key: key.into(),
            result: call(key).await,
        });
    }
    Ok(outcomes)
}

impl Workflows<'_> {
    /// If publishing fails the created draft is retained in the first outcome.
    pub async fn create_and_publish_item(
        &self,
        item: CreateItem,
        attachments: Vec<Upload>,
        options: &PublishItem,
    ) -> Result<BatchResult<Item>> {
        options.validate(false)?;
        let items = self.0.items();
        let created = items.create(item, attachments).await?;
        let published = items.publish(&created.id, options).await;
        Ok(vec![
            Outcome {
                key: "create".into(),
                result: Ok(created),
            },
            Outcome {
                key: "publish".into(),
                result: published,
            },
        ])
    }
    pub async fn publish_and_raise_item(
        &self,
        item_id: &str,
        publish: &PublishItem,
        raise: &PublishItem,
    ) -> Result<BatchResult<Item>> {
        raise.validate(true)?;
        let items = self.0.items();
        let published = items.publish(item_id, publish).await?;
        let raised = items.raise_priority(item_id, raise).await;
        Ok(vec![
            Outcome {
                key: "publish".into(),
                result: Ok(published),
            },
            Outcome {
                key: "raise".into(),
                result: raised,
            },
        ])
    }
}
